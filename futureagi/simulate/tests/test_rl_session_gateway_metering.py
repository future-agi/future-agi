"""Tests for RL session gateway metering key provisioning, settlement, and retirement."""

from __future__ import annotations

import itertools
import json
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from django.core.cache import cache
from django.db import transaction
from django.utils import timezone

from accounts.models import Organization, User
from accounts.services.offboarding import hard_erase_organization
from agentcc.models import AgentccAPIKey
from agentcc.services import auth_bridge, gateway_client
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.key_metadata import (
    KEY_BILLING_METADATA,
    PLATFORM_FUNDED_BILLING,
    RESERVED_KEY_METADATA_NAMES,
    RL_SESSION_METERING_PURPOSE,
)
from agentcc.services.log_ingestion import ingest_request_logs
from simulate.models import RlSession
from simulate.services import rl_gateway_metering, rl_sessions, sandbox_ephemeral_key
from simulate.tasks import rl_sessions as rl_tasks
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    _key,
    _sse,
    versioning_on,
)

pytestmark = pytest.mark.django_db

# Reserved keys accepted by the gateway admin create endpoint (platformSetMetadataKeys).
_PLATFORM_SET_METADATA_KEYS = frozenset(
    {
        "org_id",
        "workspace_id",
        "user_id",
        "allow_policy_override",
        "scopes",
        "budget_limit_usd",
        "budget_period",
        "billing",
        "end_users",
    }
)


class StrictControlPlaneGatewayAdmin:
    """In-memory gateway admin enforcing control-plane key rules."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.revoked: list[str] = []
        self.keys_by_raw: dict[str, dict[str, Any]] = {}
        self.keys_by_id: dict[str, dict[str, Any]] = {}
        self.revoke_down = False
        self._ids = itertools.count(1)

    def _check_reserved_metadata(self, metadata: dict[str, Any]) -> None:
        disallowed = [
            name
            for name in metadata
            if name in RESERVED_KEY_METADATA_NAMES
            and name not in _PLATFORM_SET_METADATA_KEYS
        ]
        if disallowed:
            raise GatewayClientError(
                f"reserved metadata: {', '.join(sorted(disallowed))}",
                status_code=400,
                error_code="reserved_metadata",
            )

    def _parse_expiry(self, expires_at: Any) -> datetime | None:
        if expires_at is None:
            return None
        if isinstance(expires_at, datetime):
            dt = expires_at
        else:
            dt = datetime.fromisoformat(str(expires_at).replace("Z", "+00:00"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=UTC)
        now = timezone.now()
        if dt <= now:
            raise GatewayClientError(
                "expires_at must be in the future",
                status_code=400,
                error_code="invalid_expires_at",
            )
        return dt

    def create_key(
        self,
        name: str,
        owner: str = "",
        models: list[str] | None = None,
        providers: list[str] | None = None,
        allowed_ips: list[str] | None = None,
        metadata: dict[str, Any] | None = None,
        metadata_enforcement: str = "off",
        expires_at: Any = None,
        key_type: str | None = None,
    ) -> dict[str, Any]:
        meta = {str(k): str(v) for k, v in (metadata or {}).items()}
        self._check_reserved_metadata(meta)
        parsed_expiry = self._parse_expiry(expires_at)
        if not meta.get("org_id", "").strip() or not meta.get("user_id", "").strip():
            raise GatewayClientError(
                "org_id and user_id are required",
                status_code=400,
                error_code="person_required",
            )
        if key_type == "platform_sandbox":
            now = timezone.now()
            if (
                not models
                or parsed_expiry is None
                or (parsed_expiry - now) > timedelta(hours=24)
            ):
                raise GatewayClientError(
                    "a platform_sandbox key requires models and an expires_at at most 24 hours ahead",
                    status_code=400,
                    error_code="invalid_key_type",
                )
        elif key_type is not None:
            raise GatewayClientError(
                "key_type, when set, must be platform_sandbox",
                status_code=400,
                error_code="invalid_key_type",
            )

        n = next(self._ids)
        key_id = f"gk-cp-{n:04d}"
        raw_key = f"sk-agentcc-cp-secret-{n:04d}"
        entry = {
            "id": key_id,
            "key": raw_key,
            "key_prefix": raw_key[:13],
            "name": name,
            "owner": owner,
            "models": list(models or []),
            "providers": list(providers or []) if providers is not None else None,
            "allowed_ips": allowed_ips,
            "metadata": meta,
            "metadata_enforcement": metadata_enforcement,
            "expires_at": parsed_expiry.isoformat() if parsed_expiry else None,
            "key_type": key_type,
        }
        self.created.append(entry)
        self.keys_by_raw[raw_key] = entry
        self.keys_by_id[key_id] = entry
        return entry

    def revoke_key(self, key_id: str) -> dict[str, Any]:
        if self.revoke_down:
            raise GatewayClientError("gateway unreachable", status_code=503)
        self.revoked.append(key_id)
        entry = self.keys_by_id.pop(key_id, None)
        if entry is not None:
            self.keys_by_raw.pop(entry["key"], None)
        return {}


@pytest.fixture
def strict_gateway(monkeypatch):
    gw = StrictControlPlaneGatewayAdmin()
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    rl_sessions._RL_GATEWAY_KEY_IDS.clear()
    cache.clear()
    monkeypatch.setattr(gateway_client, "get_gateway_client", lambda: gw)
    monkeypatch.setattr("agentcc.services.auth_bridge.get_gateway_client", lambda: gw)
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_build_gateway_admin_client", lambda: gw
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_registry_redis_client", lambda: None
    )
    monkeypatch.setattr(
        gateway_client, "AGENTCC_GATEWAY_INTERNAL_URL", "http://agentcc-gateway:8080"
    )
    monkeypatch.delenv("AGENTCC_GATEWAY_PUBLIC_URL", raising=False)
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    yield gw
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    rl_sessions._RL_GATEWAY_KEY_IDS.clear()
    cache.clear()


@pytest.fixture
def platform_org(settings, strict_gateway):
    org = Organization.objects.create(name="Platform Metering Org")
    settings.RL_METERING_PLATFORM_ORG_ID = str(org.id)
    settings.RL_METERING_SETTLE_DELAY_SECONDS = 120
    settings.AGENTCC_GATEWAY_PUBLIC_URL = None
    return org


@pytest.fixture
def charges(monkeypatch):
    from ee.usage.deployment import DeploymentMode

    emitted: list[Any] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr(DeploymentMode, "is_oss", staticmethod(lambda: False))
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    return emitted


@pytest.fixture
def scheduled(monkeypatch):
    started: list[dict[str, Any]] = []

    def apply_async(args=None, kwargs=None, queue=None, **options):
        started.append({"args": list(args or []), **options})

    monkeypatch.setattr(rl_tasks.settle_rl_episode_usage, "apply_async", apply_async)
    return started


def _session(lock, **fields):
    environment = lock.environment
    user = User.objects.filter(organization=environment.organization).first()
    defaults: dict[str, Any] = {
        "api_key": _key(environment.organization, environment.workspace, user),
        "organization": environment.organization,
        "workspace": environment.workspace,
        "locked_version": lock,
        "sandbox_token": "tok-metering",
        "last_seen_at": timezone.now(),
        "expires_at": timezone.now() + timedelta(minutes=15),
        "task": "refund-within-window",
        "state": RlSession.State.READY,
    }
    defaults.update(fields)
    return RlSession.no_workspace_objects.create(**defaults)


def _sim_env(**extra: str) -> dict[str, str]:
    return {
        "AGENTCC_BASE_URL": "https://sandbox-gw.example.test/v1",
        "AGENTCC_API_KEY": "shared-platform-key",
        "ALK_CLAUDE_GATEWAY_API_KEY": "shared-platform-key",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        **extra,
    }


def _finished(session: RlSession, usage: dict[str, Any] | None, graded: bool = True):
    answer = {
        "ok": True,
        "output": {
            "blocks": [],
            "reward": 1.0 if graded else None,
            "finished": True,
            "metadata": {
                "futureagi_grading": {
                    "graded": graded,
                    "status": "passed" if graded else "errored",
                },
                **({"futureagi_usage": usage} if usage is not None else {}),
            },
        },
    }
    rl_sessions.record_call(
        session.id, b'{"name": "end_conversation"}', _sse(("end", json.dumps(answer)))
    )


def _record(amount: int) -> dict[str, Any]:
    return {
        "action": "text_call",
        "scenario_key": "refund-within-window",
        "amount": amount,
        "funding": "platform",
        "outcome": "completed",
        "failure_domain": None,
        "occurred_at": timezone.now().isoformat(),
    }


def _log_entry(key_id: str, org: Organization, *, req_id: str, prompt: int, comp: int):
    return {
        "request_id": req_id,
        "timestamp": timezone.now().isoformat(),
        "model": "vertex_ai/gemini-3.8-flash",
        "resolved_model": "vertex_ai/gemini-3.8-flash",
        "provider": "vertex_ai",
        "prompt_tokens": prompt,
        "completion_tokens": comp,
        "total_tokens": prompt + comp,
        "status_code": 200,
        "latency_ms": 200,
        "is_stream": False,
        "is_error": False,
        "cache_hit": False,
        "fallback_used": False,
        "guardrail_triggered": False,
        "cost": 0,
        "auth_key_id": key_id,
        "session_id": "",
        "metadata": {"org_id": str(org.id), "key_org_id": str(org.id)},
    }


def test_control_plane_gateway_accepts_expiring_platform_sandbox_metering_key(
    lock, platform_org, strict_gateway
):
    """Metering key creation satisfies control-plane org/user metadata,
    platform_sandbox constraints, bounded expiry, and stays out of key sync."""
    session = _session(lock)
    updated_env = rl_gateway_metering.bind_session_key(session, _sim_env())
    session.refresh_from_db()

    assert session.metering_gateway_key_id
    assert updated_env["AGENTCC_API_KEY"] != "shared-platform-key"
    assert updated_env["ALK_CLAUDE_GATEWAY_API_KEY"] == updated_env["AGENTCC_API_KEY"]

    [created] = strict_gateway.created
    assert created["key_type"] == "platform_sandbox"
    assert created["metadata"]["org_id"] == str(platform_org.id)
    assert created["metadata"]["user_id"] == f"rl-session:{session.id}"
    assert created["metadata"]["ephemeral"] == "true"
    assert created["metadata"]["purpose"] == RL_SESSION_METERING_PURPOSE
    assert created["metadata"]["rl_session_id"] == str(session.id)
    assert created["metadata"][KEY_BILLING_METADATA] == PLATFORM_FUNDED_BILLING
    assert created["expires_at"] is not None

    api_key = AgentccAPIKey.no_workspace_objects.get(
        gateway_key_id=session.metering_gateway_key_id
    )
    assert api_key.expires_at is not None
    remaining = api_key.expires_at - timezone.now()
    assert timedelta(minutes=1) < remaining <= timedelta(hours=24)
    # Ephemeral platform_sandbox metering keys are not overwritten by bulk key sync.
    assert (
        not auth_bridge.gateway_loadable_keys(platform_org)
        .filter(pk=api_key.pk)
        .exists()
    )


def test_hosted_public_url_match_mints_metering_key(
    lock, platform_org, strict_gateway, monkeypatch
):
    """A hosted install where the sandbox URL matches the public gateway URL
    mints and binds the session metering key."""
    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://gateway.eu.example.test")
    monkeypatch.setenv(
        "ALK_HOSTED_AGENTCC_BASE_URL", "https://gateway.eu.example.test/v1"
    )
    session = _session(lock)
    updated_env = rl_gateway_metering.bind_session_key(session, _sim_env())
    session.refresh_from_db()

    assert session.metering_gateway_key_id
    assert updated_env["AGENTCC_API_KEY"] == strict_gateway.created[0]["key"]


def test_three_distinct_hosts_for_one_gateway_verified_and_bound(
    lock, platform_org, strict_gateway, monkeypatch
):
    """Three distinct hosts (internal admin, public, and sandbox) serving the
    same gateway verify the newly minted key and bind it to the session."""
    monkeypatch.setattr(
        gateway_client,
        "AGENTCC_GATEWAY_INTERNAL_URL",
        "http://gateway-internal.svc.cluster.local:8080",
    )
    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://gateway.us.example.test")
    monkeypatch.setenv(
        "ALK_HOSTED_AGENTCC_BASE_URL", "https://sandbox-gw.us.example.test/v1"
    )

    probes: list[tuple[str, str]] = []

    def fake_get(url: str, *, headers: dict[str, str], **_kwargs: Any):
        auth_header = headers.get("Authorization", "")
        probes.append((url, auth_header))
        token = auth_header.removeprefix("Bearer ").strip()
        if (
            urlsplit(url).hostname == "sandbox-gw.us.example.test"
            and urlsplit(url).path == "/v1/models"
            and token in strict_gateway.keys_by_raw
        ):
            return httpx.Response(200, json={"object": "list", "data": []})
        return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})

    monkeypatch.setattr(httpx, "get", fake_get)

    session = _session(lock)
    updated_env = rl_gateway_metering.bind_session_key(session, _sim_env())
    session.refresh_from_db()

    assert session.metering_gateway_key_id
    assert updated_env["AGENTCC_API_KEY"] == strict_gateway.created[0]["key"]
    assert probes == [
        (
            "https://sandbox-gw.us.example.test/v1/models",
            f"Bearer {strict_gateway.created[0]['key']}",
        )
    ]
    assert strict_gateway.revoked == []


def test_different_sandbox_gateway_is_refused_and_minted_key_is_revoked(
    lock, platform_org, strict_gateway, monkeypatch
):
    """A sandbox host belonging to a different gateway rejects the newly minted
    key; the control plane revokes that key and leaves the session unbound."""
    monkeypatch.setattr(
        gateway_client,
        "AGENTCC_GATEWAY_INTERNAL_URL",
        "http://gateway-internal.svc.cluster.local:8080",
    )
    monkeypatch.setenv("AGENTCC_GATEWAY_PUBLIC_URL", "https://gateway.us.example.test")
    monkeypatch.setenv(
        "ALK_HOSTED_AGENTCC_BASE_URL", "https://different-gw.other.example/v1"
    )

    probes: list[str] = []

    def fake_get(url: str, *, headers: dict[str, str], **_kwargs: Any):
        probes.append(url)
        return httpx.Response(401, json={"error": {"code": "invalid_api_key"}})

    monkeypatch.setattr(httpx, "get", fake_get)

    session = _session(lock)
    original_env = _sim_env()
    returned = rl_gateway_metering.bind_session_key(session, original_env)
    session.refresh_from_db()

    assert returned == original_env
    assert session.metering_gateway_key_id == ""
    assert probes == ["https://different-gw.other.example/v1/models"]
    assert len(strict_gateway.created) == 1
    assert strict_gateway.revoked == [strict_gateway.created[0]["id"]]
    api_key = AgentccAPIKey.no_workspace_objects.get(
        gateway_key_id=strict_gateway.created[0]["id"]
    )
    assert api_key.status == AgentccAPIKey.REVOKED


def test_fallback_ephemeral_key_waits_for_late_gateway_log_before_charging(
    lock,
    platform_org,
    strict_gateway,
    charges,
    scheduled,
    django_capture_on_commit_callbacks,
):
    """Fallback per-session keys defer charging through the settlement task so
    log rows flushed after episode completion are included in the charge."""
    session = _session(lock)
    sim_env = _sim_env()
    key_id = rl_sessions._bind_rl_ephemeral_gateway_key(session, sim_env)
    assert key_id
    session.refresh_from_db()

    # Initial calls already flushed before the episode ends.
    ingest_request_logs(
        [
            _log_entry(
                key_id,
                platform_org,
                req_id=f"req-early-{session.id}",
                prompt=1200,
                comp=400,
            ),
        ]
    )

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(100), graded=True)

    assert [e for e in charges if e.event_type == "text_call"] == []
    assert len(scheduled) == 1
    assert scheduled[0]["start_delay"] == timedelta(seconds=120)

    # Final model call reaches the log a few seconds after the episode finished.
    ingest_request_logs(
        [
            _log_entry(
                key_id,
                platform_org,
                req_id=f"req-late-{session.id}",
                prompt=900,
                comp=350,
            ),
        ]
    )

    with django_capture_on_commit_callbacks(execute=True):
        outcome = rl_gateway_metering.settle_episode_usage(
            str(session.id),
            scheduled[0]["args"][1],
            billable=scheduled[0]["args"][2],
        )

    assert outcome == "metered"
    text_charges = [e for e in charges if e.event_type == "text_call"]
    assert len(text_charges) == 1
    assert text_charges[0].amount == (1200 + 400) + (900 + 350)
    session.refresh_from_db()
    assert session.metering_settled_at is not None

    # Cache-only fallback key (without metering_gateway_key_id stored on the row)
    # also defers settlement and charges late-arriving logs.
    session_cached = _session(lock)
    cached_key_id = f"gk-cached-{session_cached.id}"
    rl_sessions._remember_rl_gateway_key_id(
        session_cached.id, cached_key_id, organization_id=str(platform_org.id)
    )
    ingest_request_logs(
        [
            _log_entry(
                cached_key_id,
                platform_org,
                req_id=f"req-cached-early-{session_cached.id}",
                prompt=500,
                comp=100,
            )
        ]
    )
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session_cached, _record(10), graded=True)
    assert len(scheduled) == 2
    assert len([e for e in charges if e.event_type == "text_call"]) == 1

    ingest_request_logs(
        [
            _log_entry(
                cached_key_id,
                platform_org,
                req_id=f"req-cached-late-{session_cached.id}",
                prompt=300,
                comp=50,
            )
        ]
    )
    with django_capture_on_commit_callbacks(execute=True):
        outcome_cached = rl_gateway_metering.settle_episode_usage(
            str(session_cached.id),
            scheduled[1]["args"][1],
            billable=scheduled[1]["args"][2],
        )
    assert outcome_cached == "metered"
    text_charges = [e for e in charges if e.event_type == "text_call"]
    assert len(text_charges) == 2
    assert text_charges[1].amount == (500 + 100) + (300 + 50)


def test_interrupted_episode_counts_recorded_moves_without_finished_at(
    lock,
    platform_org,
    strict_gateway,
    charges,
    django_capture_on_commit_callbacks,
):
    """An interrupted episode with empty finished_at counts its recorded moves."""
    session = _session(
        lock,
        finished_at=None,
        moves=[
            {"tool": "say", "ok": True},
            {"tool": "lookup", "ok": True},
            {"tool": "say", "ok": True},
            {"tool": "update", "ok": True},
        ],
    )
    assert rl_gateway_metering._server_move_count(session) == 4

    rl_gateway_metering.bind_session_key(session, _sim_env())
    session.refresh_from_db()

    # Settling on the final retry with no gateway log rows uses the 4-move floor.
    with django_capture_on_commit_callbacks(execute=True):
        outcome = rl_gateway_metering.settle_episode_usage(
            str(session.id), None, billable=True, attempt=2
        )

    assert outcome == "fallback"
    text_charges = [e for e in charges if e.event_type == "text_call"]
    assert len(text_charges) == 1
    assert text_charges[0].amount == 4


def test_organization_erasure_retires_active_rl_session_metering_keys(
    platform_org, strict_gateway, monkeypatch, django_capture_on_commit_callbacks
):
    """Hard-erasing an organization revokes active RL session metering keys
    bound to its sessions, and retries via sweep if the gateway was unavailable."""
    from simulate.tasks.environment_erasure import (
        purge_organization_environment_storage_task,
    )

    monkeypatch.setattr(
        purge_organization_environment_storage_task, "delay", lambda *_a, **_kw: None
    )

    customer_org = Organization.objects.create(name="Erased RL Customer Org")
    session_ok = RlSession.no_workspace_objects.create(
        organization=customer_org,
        sandbox_token="tok-ok",
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=15),
        state=RlSession.State.READY,
    )
    rl_gateway_metering.bind_session_key(session_ok, _sim_env())
    session_ok.refresh_from_db()
    key_id_ok = session_ok.metering_gateway_key_id
    assert key_id_ok
    customer_org_id = customer_org.id

    # Rollback must not revoke the live metering key.
    class _AbortErase(Exception):
        pass

    with pytest.raises(_AbortErase):
        with django_capture_on_commit_callbacks(execute=True):
            with transaction.atomic():
                hard_erase_organization(
                    Organization.objects.get(id=customer_org_id),
                    skip_stripe_check=True,
                )
                raise _AbortErase()

    assert strict_gateway.revoked == []
    assert (
        AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id_ok).status
        == AgentccAPIKey.ACTIVE
    )

    # Committed hard erase revokes the key on the gateway and marks it REVOKED.
    with django_capture_on_commit_callbacks(execute=True):
        hard_erase_organization(
            Organization.objects.get(id=customer_org_id),
            skip_stripe_check=True,
        )

    assert key_id_ok in strict_gateway.revoked
    assert (
        AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id_ok).status
        == AgentccAPIKey.REVOKED
    )

    # Second org whose erase occurs while the gateway is temporarily unavailable:
    # the sweep retries and revokes the orphaned active metering key once healthy.
    org2 = Organization.objects.create(name="Erased During Gateway Outage Org")
    s2 = RlSession.no_workspace_objects.create(
        organization=org2,
        sandbox_token="tok-2",
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=15),
        state=RlSession.State.READY,
    )
    rl_gateway_metering.bind_session_key(s2, _sim_env())
    s2.refresh_from_db()
    key_id_2 = s2.metering_gateway_key_id
    assert key_id_2

    strict_gateway.revoke_down = True
    with django_capture_on_commit_callbacks(execute=True):
        hard_erase_organization(org2, skip_stripe_check=True)

    assert key_id_2 not in strict_gateway.revoked
    assert (
        AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id_2).status
        == AgentccAPIKey.ACTIVE
    )

    strict_gateway.revoke_down = False
    revoked, failed = rl_gateway_metering.revoke_ended_session_keys(
        rl_sessions._TERMINAL
    )
    assert (revoked, failed) == (1, 0)
    assert key_id_2 in strict_gateway.revoked
    assert (
        AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id_2).status
        == AgentccAPIKey.REVOKED
    )

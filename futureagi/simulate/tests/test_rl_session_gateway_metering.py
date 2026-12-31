"""Tests for per-session RL gateway keys, settlement, and cleanup."""

from __future__ import annotations

import hashlib
import itertools
import json
import weakref
from datetime import timedelta
from typing import Any

import pytest
from django.core.cache import cache
from django.utils import timezone

from agentcc.models import (
    AgentccAPIKey,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
)
from agentcc.services.key_metadata import (
    KEY_BILLING_METADATA,
    PLATFORM_FUNDED_BILLING,
)
from agentcc.services.log_ingestion import ingest_request_logs
from simulate.models import RlSession
from simulate.services import (
    hosted_harness_gateway,
    rl_gateway_metering,
    rl_sessions,
    sandbox_ephemeral_key,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import (
    _SIMULATOR_SECRETS_PATH,
)
from simulate.services.hosted_harness_gateway import (
    _platform_simulator_material as _real_platform_simulator_material,
)
from simulate.tasks import rl_sessions as rl_tasks
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    _create,
    _key,
    _open,
    _sse,
    provider,
    versioning_on,
)

pytestmark = pytest.mark.django_db

_SHARED_KEY = "sk-shared-platform-harness-key"


class _FakeGatewayAdmin:
    """In-memory gateway admin client capturing key minting and revocation."""

    def __init__(self) -> None:
        self.created: list[dict[str, Any]] = []
        self.revoked: list[str] = []
        self.fail_create = False
        self.empty_create = False
        self._ids = itertools.count(1)

    def create_key(
        self,
        *,
        name: str,
        owner: str = "",
        models: Any = None,
        providers: Any = None,
        metadata: Any = None,
        expires_at: Any = None,
        key_type: str | None = None,
        **extra: Any,
    ) -> dict[str, Any]:
        if self.fail_create:
            raise RuntimeError("gateway admin unavailable")
        n = next(self._ids)
        self.created.append(
            {
                "name": name,
                "owner": owner,
                "models": list(models) if models is not None else None,
                "providers": providers,
                "metadata": dict(metadata or {}),
                "expires_at": expires_at,
                "key_type": key_type,
                **extra,
            }
        )
        if self.empty_create:
            return {"id": "", "key": ""}
        return {
            "id": f"gk-rl-ephem-{n:04d}",
            "key": f"sk-agentcc-rl-ephem-{n:04d}",
            "key_prefix": "sk-agentcc-rl",
            "models": list(models or []),
        }

    def revoke_key(self, key_id: str) -> dict[str, Any]:
        self.revoked.append(key_id)
        return {}


@pytest.fixture
def fake_gateway(monkeypatch):
    fake = _FakeGatewayAdmin()
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    cache.clear()
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_registry_redis_client", lambda: None
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_build_gateway_admin_client", lambda: fake
    )
    monkeypatch.setenv("AGENTCC_ADMIN_TOKEN", "admin-token-test")
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    yield fake
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    cache.clear()


@pytest.fixture
def platform_org(settings):
    from accounts.models import Organization

    org = Organization.objects.create(name="RL Platform Org")
    settings.RL_METERING_PLATFORM_ORG_ID = str(org.id)
    settings.RL_METERING_SETTLE_DELAY_SECONDS = 120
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

    def _apply_async(args=None, kwargs=None, queue=None, **options):
        started.append({"args": list(args or []), **options})

    monkeypatch.setattr(rl_tasks.settle_rl_episode_usage, "apply_async", _apply_async)
    return started


def _sim_material() -> dict[str, str]:
    return {
        "AGENTCC_BASE_URL": "https://gateway.example",
        "AGENTCC_API_KEY": _SHARED_KEY,
        "ALK_CLAUDE_GATEWAY_URL": "https://gateway.example",
        "ALK_CLAUDE_GATEWAY_API_KEY": _SHARED_KEY,
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
    }


def _create_starting_session(lock, **fields: Any) -> RlSession:
    from accounts.models import User

    environment = lock.environment
    user = User.objects.filter(organization=environment.organization).first()
    defaults: dict[str, Any] = {
        "api_key": _key(environment.organization, environment.workspace, user),
        "organization": environment.organization,
        "workspace": environment.workspace,
        "locked_version": lock,
        "sandbox_token": "tok-session",
        "last_seen_at": timezone.now(),
        "boot_started_at": timezone.now(),
        "expires_at": timezone.now() + timedelta(minutes=15),
        "task": "refund-within-window",
        "state": RlSession.State.STARTING,
        "provider_ref": "",
    }
    defaults.update(fields)
    return RlSession.no_workspace_objects.create(**defaults)


_REQ_SEQ = itertools.count(1)


def _gateway_entry(
    key_id: str,
    org: Any,
    *,
    prompt: int,
    completion: int,
    model: str = "vertex_ai/gemini-3.8-flash",
) -> dict[str, Any]:
    n = next(_REQ_SEQ)
    return {
        "request_id": f"req-rls-{n}",
        "timestamp": timezone.now().isoformat(),
        "model": model,
        "resolved_model": model,
        "provider": "vertex_ai",
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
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
        "metadata": {
            "org_id": str(org.id),
            "key_org_id": str(org.id),
            f"key_{KEY_BILLING_METADATA}": PLATFORM_FUNDED_BILLING,
        },
    }


def _record(amount: int, **extra: Any) -> dict[str, Any]:
    return {
        "action": "text_call",
        "scenario_key": "ep-1",
        "amount": amount,
        "funding": "platform",
        "outcome": "completed",
        "failure_domain": None,
        "occurred_at": "2026-12-31T10:00:00+00:00",
        **extra,
    }


def test_two_boots_on_one_session_rotate_key_and_never_pass_shared_key(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    monkeypatch,
):
    """A second boot on the same session revokes the first key, stores the new key id
    and organization, and uploads only the new key to the second sandbox."""
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)

    rl_sessions._boot(session, provider)
    session.refresh_from_db()
    first_key_id = session.metering_gateway_key_id
    assert first_key_id == "gk-rl-ephem-0001"
    assert getattr(session, "metering_gateway_organization_id", "") == str(
        platform_org.id
    )
    first_secrets = json.loads(provider.uploads[_SIMULATOR_SECRETS_PATH])
    assert first_secrets["AGENTCC_API_KEY"] == "sk-agentcc-rl-ephem-0001"
    assert first_secrets["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-agentcc-rl-ephem-0001"
    assert _SHARED_KEY not in json.dumps(first_secrets)

    # Simulate a boot retry on the same session.
    RlSession.no_workspace_objects.filter(id=session.id).update(
        state=RlSession.State.STARTING,
        provider_ref="",
        sandbox_deleted_at=None,
    )
    session.refresh_from_db()
    rl_sessions._boot(session, provider)
    session.refresh_from_db()

    second_key_id = session.metering_gateway_key_id
    assert second_key_id == "gk-rl-ephem-0002"
    assert getattr(session, "metering_gateway_organization_id", "") == str(
        platform_org.id
    )
    assert first_key_id in fake_gateway.revoked
    second_secrets = json.loads(provider.uploads[_SIMULATOR_SECRETS_PATH])
    assert second_secrets["AGENTCC_API_KEY"] == "sk-agentcc-rl-ephem-0002"
    assert second_secrets["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-agentcc-rl-ephem-0002"
    assert _SHARED_KEY not in json.dumps(second_secrets)
    assert "sk-agentcc-rl-ephem-0001" not in json.dumps(second_secrets)


def test_boot_cas_loss_revokes_new_key_and_keeps_winner_sandbox(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    monkeypatch,
):
    """When a racing boot loses the compare-and-set on metering_gateway_key_id, it
    revokes its newly minted key and returns without deleting the winner's sandbox."""
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)
    original_issue = sandbox_ephemeral_key.issue_platform_sandbox_key

    def _issue_while_winner_binds(**kwargs: Any):
        minted = original_issue(**kwargs)
        RlSession.no_workspace_objects.filter(id=session.id).update(
            metering_gateway_key_id="gk-winner-0001",
            metering_gateway_organization_id=str(platform_org.id),
            provider_ref="sbx-winner",
        )
        return minted

    monkeypatch.setattr(
        sandbox_ephemeral_key, "issue_platform_sandbox_key", _issue_while_winner_binds
    )
    deleted: list[Any] = []
    monkeypatch.setattr(
        rl_sessions, "_delete_sandbox", lambda sid, **_kw: deleted.append(sid) or True
    )

    rl_sessions.boot(session.id)

    session.refresh_from_db()
    assert session.state == RlSession.State.STARTING
    assert session.metering_gateway_key_id == "gk-winner-0001"
    assert session.provider_ref == "sbx-winner"
    assert fake_gateway.revoked == ["gk-rl-ephem-0001"]
    assert deleted == []
    assert provider.sandboxes == {}
    assert provider.servers == []


@pytest.mark.parametrize(
    "failure_mode", ["exception", "empty_response", "returns_none"]
)
def test_cloud_boot_refuses_503_without_sandbox_when_mint_fails(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    settings,
    monkeypatch,
    failure_mode,
):
    """On Cloud, a mint failure or empty key refuses with 503 and creates no sandbox."""
    settings.CLOUD_DEPLOYMENT = "US"
    settings.RL_METERING_PLATFORM_ORG_ID = str(platform_org.id)
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    if failure_mode == "exception":
        fake_gateway.fail_create = True
    elif failure_mode == "empty_response":
        fake_gateway.empty_create = True
    else:
        monkeypatch.setattr(
            sandbox_ephemeral_key,
            "issue_platform_sandbox_key",
            lambda **_kwargs: None,
        )

    session = _create_starting_session(lock)
    with pytest.raises(HostedHarnessError) as exc_info:
        rl_sessions._boot(session, provider)
    assert exc_info.value.status_code == 503

    rl_sessions.boot(session.id)
    session.refresh_from_db()
    assert session.state == RlSession.State.FAILED
    assert session.provider_ref == ""
    assert session.metering_gateway_key_id == ""
    assert provider.sandboxes == {}
    assert provider.servers == []


def test_self_hosted_boot_falls_back_with_empty_stored_id_when_mint_fails(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    settings,
    monkeypatch,
):
    """On self-hosted deployments, a mint failure falls back and leaves key id empty."""
    settings.CLOUD_DEPLOYMENT = ""
    fake_gateway.fail_create = True
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )

    session = _create_starting_session(lock)
    rl_sessions._boot(session, provider)

    session.refresh_from_db()
    assert session.state == RlSession.State.READY
    assert session.metering_gateway_key_id == ""
    assert getattr(session, "metering_gateway_organization_id", "") == ""
    secrets = json.loads(provider.uploads[_SIMULATOR_SECRETS_PATH])
    assert secrets["AGENTCC_API_KEY"] == _SHARED_KEY


def test_cloud_without_opt_in_mints_for_rl_but_not_for_hosted_builds(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    fake_gateway,
    settings,
    monkeypatch,
):
    """On Cloud with none of the three per-run key settings set, an RL session mints
    its own gateway key while a build/run launch keeps the shared harness key."""
    from accounts.models import Organization

    org = Organization.objects.create(name="Cloud Platform Via Harness Key")
    settings.CLOUD_DEPLOYMENT = "US"
    settings.RL_METERING_PLATFORM_ORG_ID = ""
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", _SHARED_KEY)
    AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id="gk-harness-cloud",
        name="harness",
        key_hash=hashlib.sha256(_SHARED_KEY.encode()).hexdigest(),
    )

    # A build/run launch does not mint without Cloud opt-in.
    build_env = _real_platform_simulator_material(
        run_id="build-cloud-unconfigured-1",
        organization_id=lock.environment.organization_id,
        ttl_seconds=600,
    )
    assert build_env["AGENTCC_API_KEY"] == _SHARED_KEY
    assert fake_gateway.created == []

    # An RL session on the same Cloud deployment does mint its own key.
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)
    rl_sessions._boot(session, provider)
    session.refresh_from_db()

    assert session.metering_gateway_key_id == "gk-rl-ephem-0001"
    assert getattr(session, "metering_gateway_organization_id", "") == str(org.id)
    assert len(fake_gateway.created) == 1
    secrets = json.loads(provider.uploads[_SIMULATOR_SECRETS_PATH])
    assert secrets["AGENTCC_API_KEY"] == "sk-agentcc-rl-ephem-0001"

    # Explicit AGENTCC_SANDBOX_EPHEMERAL_KEYS=false still disables minting for RL.
    monkeypatch.setenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", "false")
    disabled_session = _create_starting_session(lock)
    rl_sessions._boot(disabled_session, provider)
    disabled_session.refresh_from_db()
    assert disabled_session.metering_gateway_key_id == ""
    assert len(fake_gateway.created) == 1

    # Explicit AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY=false still allows fallback on failure.
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "false")
    fake_gateway.fail_create = True
    fallback_session = _create_starting_session(lock)
    rl_sessions._boot(fallback_session, provider)
    fallback_session.refresh_from_db()
    assert fallback_session.state == RlSession.State.READY
    assert fallback_session.metering_gateway_key_id == ""


def test_cloud_rl_blank_ephemeral_keys_env_mints_while_false_disables(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    fake_gateway,
    settings,
    monkeypatch,
):
    """On Cloud, blank AGENTCC_SANDBOX_EPHEMERAL_KEYS is treated as unset for RL
    sessions (minting a key and keeping builds unchanged), while explicit 'false'
    disables minting."""
    from accounts.models import Organization

    org = Organization.objects.create(name="Cloud Platform Blank Env Org")
    settings.CLOUD_DEPLOYMENT = "US"
    settings.RL_METERING_PLATFORM_ORG_ID = ""
    monkeypatch.setenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", "")
    monkeypatch.setenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", "")
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", _SHARED_KEY)
    AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id="gk-harness-cloud-blank",
        name="harness",
        key_hash=hashlib.sha256(_SHARED_KEY.encode()).hexdigest(),
    )

    # Builds still do not opt in when both env vars are blank.
    build_env = _real_platform_simulator_material(
        run_id="build-cloud-blank-1",
        organization_id=lock.environment.organization_id,
        ttl_seconds=600,
    )
    assert build_env["AGENTCC_API_KEY"] == _SHARED_KEY
    assert fake_gateway.created == []

    # RL session treats blank AGENTCC_SANDBOX_EPHEMERAL_KEYS as unset and mints a key.
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)
    rl_sessions._boot(session, provider)
    session.refresh_from_db()
    assert session.metering_gateway_key_id == "gk-rl-ephem-0001"
    assert session.metering_gateway_organization_id == str(org.id)
    assert len(fake_gateway.created) == 1

    # Explicit 'false' disables minting for RL sessions.
    monkeypatch.setenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", "false")
    disabled_session = _create_starting_session(lock)
    rl_sessions._boot(disabled_session, provider)
    disabled_session.refresh_from_db()
    assert disabled_session.metering_gateway_key_id == ""
    assert len(fake_gateway.created) == 1


def test_cache_flush_preserves_close_revoke_and_settlement(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    charges,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    """Clearing process memory and Django cache still allows close_session to revoke
    the stored key and settlement to record metered usage."""
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)
    rl_sessions._boot(session, provider)
    session.refresh_from_db()
    key_id = session.metering_gateway_key_id
    assert key_id

    ingest_request_logs(
        [_gateway_entry(key_id, platform_org, prompt=600, completion=150)]
    )

    # Flush all in-process and cache state before close and settle.
    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    cache.clear()

    # Load a fresh session row and close it; key is revoked by stored key_id.
    fresh = RlSession.no_workspace_objects.get(id=session.id)
    rl_sessions.close_session(fresh)
    assert fake_gateway.revoked == [key_id]

    # Temporal-down direct lookup also reads stored id and minting org.
    usage = rl_sessions._resolve_platform_gateway_usage(fresh)
    assert usage.key_id == key_id
    assert usage.total_tokens == 750
    assert usage.request_count == 1

    # Delayed settle task meters exact tokens from the stored columns.
    with django_capture_on_commit_callbacks(execute=True):
        outcome = rl_gateway_metering.settle_episode_usage(
            str(session.id), _record(1), billable=True, attempt=1
        )
    assert outcome == "metered"
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 750)]


@pytest.mark.parametrize("org_state", ["none", "raises", "rotated"])
def test_settle_uses_stored_minting_org_when_platform_org_changes(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    charges,
    settings,
    monkeypatch,
    django_capture_on_commit_callbacks,
    org_state,
):
    """Settlement reads logs and metric buckets under the stored minting organization
    even if platform_org() is unavailable or rotated after boot."""
    from accounts.models import Organization

    other_platform = Organization.objects.create(name="Rotated Platform Org")
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)
    rl_sessions._boot(session, provider)
    session.refresh_from_db()
    key_id = session.metering_gateway_key_id

    AgentccRequestLog.no_workspace_objects.create(
        organization=platform_org,
        request_id=f"req-org-{org_state}-{session.id}",
        api_key_id=key_id,
        model="vertex_ai/gemini-3.8-flash",
        input_tokens=400,
        output_tokens=100,
        total_tokens=500,
    )
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=platform_org,
        bucket_start=timezone.now().replace(second=0, microsecond=0),
        api_key_id=key_id,
        model="vertex_ai/gemini-3.7-flash",
        provider="vertex_ai",
        request_count=1,
        input_tokens=200,
        output_tokens=50,
        total_tokens=250,
    )

    sandbox_ephemeral_key._ACTIVE_KEY_IDS.clear()
    cache.clear()
    if org_state == "none":
        monkeypatch.setattr(rl_gateway_metering, "platform_org", lambda: None)
    elif org_state == "raises":
        monkeypatch.setattr(
            rl_gateway_metering,
            "platform_org",
            lambda: (_ for _ in ()).throw(RuntimeError("lookup error")),
        )
    else:
        settings.RL_METERING_PLATFORM_ORG_ID = str(other_platform.id)

    usage = rl_sessions._resolve_platform_gateway_usage(session)
    assert usage.total_tokens == 750
    assert usage.request_count == 2

    with django_capture_on_commit_callbacks(execute=True):
        outcome = rl_gateway_metering.settle_episode_usage(
            str(session.id), _record(1), billable=True, attempt=1
        )
    assert outcome == "metered"
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 750)]


def test_erased_organization_key_is_revoked_by_existing_sweep(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    monkeypatch,
):
    """Deleting an organization removes its sessions; the periodic ephemeral key sweep
    revokes the orphaned key without a pre_delete signal receiver."""
    from django.db.models.signals import pre_delete

    from accounts.models import Organization
    from simulate.models import HarnessEnvironmentRelease, HarnessSuiteRelease

    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    erased_org = Organization.objects.create(name="Erased RL Customer Org")
    env_release = HarnessEnvironmentRelease.no_workspace_objects.filter(
        digest=lock.environment_version.hash
    ).first()
    suite_release = HarnessSuiteRelease.no_workspace_objects.filter(
        digest=lock.suite_version.hash
    ).first()
    assert env_release is not None and suite_release is not None
    session = _create_starting_session(
        lock,
        organization=erased_org,
        workspace=None,
        locked_version=None,
        environment_release=env_release,
        suite_release=suite_release,
    )
    rl_sessions._boot(session, provider)
    session.refresh_from_db()
    key_id = session.metering_gateway_key_id
    assert key_id

    assert not any(
        getattr(
            ref() if isinstance(ref, weakref.ReferenceType) else ref,
            "__module__",
            "",
        )
        == "simulate.services.rl_gateway_metering"
        for _uid, ref, *_ in pre_delete.receivers
    )

    erased_org.delete()
    assert not RlSession.no_workspace_objects.filter(id=session.id).exists()
    assert fake_gateway.revoked == []

    counts = rl_sessions.sweep_sessions()
    assert counts["metering_keys_revoked"] == 1
    assert fake_gateway.revoked == [key_id]


def test_minted_session_key_carries_spend_budget_and_expiry(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    monkeypatch,
):
    """The single per-session key carries a grant budget cap and bounded expiry."""
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)
    rl_sessions._boot(session, provider)

    assert len(fake_gateway.created) == 1
    created = fake_gateway.created[0]
    assert created["key_type"] == "platform_sandbox"
    assert created["expires_at"] is not None
    meta = created["metadata"]
    assert float(meta["budget_limit_usd"]) > 0
    assert meta["budget_period"] == "grant"
    assert meta["org_id"] == str(platform_org.id)
    assert meta[KEY_BILLING_METADATA] == PLATFORM_FUNDED_BILLING


def test_settle_retries_when_logged_token_sum_is_zero(
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform_org,
    fake_gateway,
    charges,
    scheduled,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    """Settlement retries once when rows exist with a zero token sum, then meters once
    positive token usage is present."""
    monkeypatch.setattr(
        hosted_harness_gateway, "_platform_simulator_material", _sim_material
    )
    session = _create_starting_session(lock)
    rl_sessions._boot(session, provider)
    session.refresh_from_db()
    key_id = session.metering_gateway_key_id

    AgentccRequestLog.no_workspace_objects.create(
        organization=platform_org,
        request_id=f"req-zero-{session.id}",
        api_key_id=key_id,
        model="vertex_ai/gemini-3.8-flash",
        input_tokens=0,
        output_tokens=0,
        total_tokens=0,
    )

    with django_capture_on_commit_callbacks(execute=True):
        first = rl_gateway_metering.settle_episode_usage(
            str(session.id), _record(1), billable=True, attempt=1
        )
    assert first == "retry"
    assert len(scheduled) == 1
    assert scheduled[0]["args"][-1] == 2
    assert charges == []

    AgentccRequestLog.no_workspace_objects.create(
        organization=platform_org,
        request_id=f"req-nonzero-{session.id}",
        api_key_id=key_id,
        model="vertex_ai/gemini-3.8-flash",
        input_tokens=800,
        output_tokens=200,
        total_tokens=1000,
    )
    with django_capture_on_commit_callbacks(execute=True):
        second = rl_gateway_metering.settle_episode_usage(
            str(session.id), _record(1), billable=True, attempt=2
        )
    assert second == "metered"
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 1000)]


def test_server_move_count_for_active_and_finished_sessions(lock):
    """_server_move_count returns recorded move count for active sessions and excludes
    the terminal move after completion."""
    active = _create_starting_session(
        lock,
        state=RlSession.State.READY,
        finished_at=None,
        moves=[{"tool": "a"}, {"tool": "b"}, {"tool": "c"}],
    )
    assert rl_gateway_metering._server_move_count(active) == 3

    finished = _create_starting_session(
        lock,
        state=RlSession.State.CLOSED,
        finished_at=timezone.now(),
        moves=[{"tool": "a"}, {"tool": "b"}, {"tool": "end_conversation"}],
    )
    assert rl_gateway_metering._server_move_count(finished) == 2

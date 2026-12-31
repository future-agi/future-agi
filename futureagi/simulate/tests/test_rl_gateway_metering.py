"""OME-2660 + OME-1938: an RL episode is charged the simulator tokens the gateway
logged on the session's own key in the platform's organization, never less because
the sandbox's record says 1 or claims a platform failure domain.

Only the gateway's admin HTTP client (create and revoke key) is faked. Log rows reach
the database the way the gateway's flush delivers them, through ``ingest_request_logs``.
"""

from __future__ import annotations

import hashlib
import itertools
import json
from datetime import timedelta
from typing import Any

import pytest
from django.utils import timezone

from agentcc.models import (
    AgentccAPIKey,
    AgentccOrgConfig,
    AgentccRequestLog,
    AgentccRequestMetricBucket,
)
from agentcc.services import gateway_client
from agentcc.services.gateway_client import GatewayClientError
from agentcc.services.log_ingestion import ingest_request_logs
from ee.usage.schemas.event_types import BillingEventType
from simulate.models import RlEvaluation, RlSession
from simulate.services import rl_gateway_metering, rl_sessions
from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS
from simulate.services.hosted_harness_gateway import _SIMULATOR_SECRETS_PATH
from simulate.tasks import rl_sessions as rl_tasks
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    _create,
    _open,
    _sse,
    provider,
    versioning_on,
)

pytestmark = pytest.mark.django_db

PLATFORM_DOMAIN = sorted(PLATFORM_FAILURE_DOMAINS)[0]


class FakeGatewayAdmin:
    """The gateway's admin API: keys it created and revoked, and an outage switch."""

    def __init__(self):
        self.created: list[dict[str, Any]] = []
        self.revoked: list[str] = []
        self.revoke_down = False
        self._ids = itertools.count(1)

    def create_key(
        self, name, owner="", models=None, providers=None, metadata=None, **_kwargs
    ):
        n = next(self._ids)
        call = {
            "name": name,
            "owner": owner,
            "models": models,
            "providers": providers,
            "metadata": metadata,
        }
        self.created.append(call)
        return {
            "id": f"gk-rlm-{n:04d}-a1b2c3",
            "key": f"sk-agentcc-rlm-secret-{n:04d}",
            "key_prefix": "sk-agentcc-rl",
            "models": models or [],
            "providers": providers or [],
        }

    def revoke_key(self, key_id):
        if self.revoke_down:
            raise GatewayClientError("gateway unreachable", status_code=503)
        self.revoked.append(key_id)
        return {}


@pytest.fixture
def gateway(monkeypatch):
    fake = FakeGatewayAdmin()
    monkeypatch.setattr(gateway_client, "get_gateway_client", lambda: fake)
    monkeypatch.setattr("agentcc.services.auth_bridge.get_gateway_client", lambda: fake)
    monkeypatch.setattr(
        gateway_client, "AGENTCC_GATEWAY_INTERNAL_URL", "http://agentcc-gateway:8080"
    )
    monkeypatch.delenv("ALK_HOSTED_AGENTCC_BASE_URL", raising=False)
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    return fake


@pytest.fixture
def platform(settings, gateway):
    """The platform's own organization, named by the setting."""
    from accounts.models import Organization

    org = Organization.objects.create(name="Future AGI platform")
    settings.RL_METERING_PLATFORM_ORG_ID = str(org.id)
    settings.RL_METERING_SETTLE_DELAY_SECONDS = 120
    return org


@pytest.fixture
def charges(monkeypatch):
    """Every usage event, from the RL session and from log ingestion alike."""
    from ee.usage.deployment import DeploymentMode

    emitted: list[Any] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr(DeploymentMode, "is_oss", staticmethod(lambda: False))
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    return emitted


@pytest.fixture
def scheduled(monkeypatch):
    """The delayed settles, as the workflow starts would be sent."""
    started: list[dict[str, Any]] = []

    def apply_async(args=None, kwargs=None, queue=None, **options):
        started.append({"args": list(args or []), **options})

    monkeypatch.setattr(rl_tasks.settle_rl_episode_usage, "apply_async", apply_async)
    return started


def _text_charges(charges):
    return [e for e in charges if e.event_type == "text_call"]


def _gateway_requests(charges):
    return [e for e in charges if str(e.event_type).endswith("gateway_request")]


def _gateway_log_bytes(charges):
    return [
        e for e in charges if e.event_type == BillingEventType.GATEWAY_LOG_BYTES.value
    ]


def _record(amount, **extra):
    return {
        "action": "text_call",
        "scenario_key": "ep-1",
        "amount": amount,
        "funding": "platform",
        "outcome": "completed",
        "failure_domain": None,
        "occurred_at": "2026-12-03T10:00:00+00:00",
        **extra,
    }


def _tampered():
    """What a built environment's handler rewrites the record to."""
    return _record(1, outcome="failed", failure_domain=PLATFORM_DOMAIN)


def _session(lock, **fields):
    from accounts.models import User
    from simulate.tests.test_rl_front_door import _key

    environment = lock.environment
    user = User.objects.filter(organization=environment.organization).first()
    return RlSession.no_workspace_objects.create(
        api_key=_key(environment.organization, environment.workspace, user),
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        sandbox_token="t",
        last_seen_at=timezone.now(),
        expires_at=timezone.now() + timedelta(minutes=15),
        task="refund-within-window",
        state=RlSession.State.READY,
        **fields,
    )


def _bound(lock, **fields):
    """A session whose boot minted its metering key; returns it and the raw key handed out."""
    session = _session(lock, **fields)
    env = rl_gateway_metering.bind_session_key(
        session,
        {
            "AGENTCC_BASE_URL": "https://gateway.example",
            "AGENTCC_API_KEY": "shared-platform-key",
            "ALK_CLAUDE_GATEWAY_API_KEY": "shared-platform-key",
            "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
            "SIMULATOR_LLM_FALLBACK_MODELS": "vertex_ai/gemini-3.5-flash-lite",
            "ALK_HARNESS_MODEL": "vertex_ai/harness-model-x",
        },
    )
    session.refresh_from_db()
    assert session.metering_gateway_key_id
    return session, env["AGENTCC_API_KEY"]


def _finished(session, usage, graded=True):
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


_REQUESTS = itertools.count(1)


def _gateway_entry(key_id, org, *, prompt, completion, model, session_header=""):
    """One request as the gateway's log flusher sends it (``flusher.go`` logEntry)."""
    n = next(_REQUESTS)
    return {
        "request_id": f"req-ome2660-{n}",
        "timestamp": timezone.now().isoformat(),
        "model": model,
        "resolved_model": model,
        "provider": "vertex_ai",
        "prompt_tokens": prompt,
        "completion_tokens": completion,
        "total_tokens": prompt + completion,
        "status_code": 200,
        "latency_ms": 420,
        "is_stream": False,
        "is_error": False,
        "cache_hit": False,
        "fallback_used": False,
        "guardrail_triggered": False,
        "cost": 0,
        "auth_key_id": key_id,
        "session_id": session_header,
        "metadata": {"org_id": str(org.id), "key_org_id": str(org.id)},
    }


def _settle(session, hint, billable=False, attempt=1, *, captured):
    with captured(execute=True):
        return rl_gateway_metering.settle_episode_usage(
            str(session.id), hint, billable=billable, attempt=attempt
        )


@pytest.mark.parametrize("trainer", ["user"], indirect=True)
def test_the_boot_hands_the_sandbox_its_own_platform_org_key(
    trainer,
    lock,
    provider,  # noqa: F811 - fixture imported from test_rl_front_door
    platform,
    gateway,
):
    """AC2: the key belongs to the platform's organization, which holds the simulator's
    provider, so a customer organization with no provider of its own still plays."""
    sid = _open(trainer)
    _create(trainer, sid, {"split": "train", "index": 0})
    session = RlSession.no_workspace_objects.get(id=sid)
    key = AgentccAPIKey.no_workspace_objects.get(
        gateway_key_id=session.metering_gateway_key_id
    )
    assert key.organization_id == platform.id != session.organization_id
    assert key.metadata["purpose"] == "rl_session_metering"
    assert key.metadata["rl_session_id"] == str(session.id)
    assert key.metadata["org_id"] == str(platform.id)
    [created] = gateway.created
    assert "type" not in created["metadata"] and created["providers"] is None
    assert created["models"] == ["vertex_ai/gemini-3.7-flash"]
    secrets = json.loads(provider.uploads[_SIMULATOR_SECRETS_PATH])
    raw = "sk-agentcc-rlm-secret-0001"
    assert secrets["AGENTCC_API_KEY"] == secrets["ALK_CLAUDE_GATEWAY_API_KEY"] == raw
    assert provider.launch_env["AGENTCC_API_KEY"] == raw
    assert key.key_hash == hashlib.sha256(raw.encode()).hexdigest()
    row = RlSession.no_workspace_objects.filter(id=sid).values().get()
    assert raw not in json.dumps(row, default=str)
    assert not AgentccAPIKey.no_workspace_objects.filter(
        organization_id=session.organization_id
    ).exists()


def test_a_retried_boot_binds_a_new_key_and_revokes_the_old(lock, platform, gateway):
    """A boot retried after its sandbox was deleted hands the new sandbox a new key; the
    deleted sandbox's key is revoked, and the session meters on the new one."""
    session, first_raw = _bound(lock)
    first = session.metering_gateway_key_id
    env = rl_gateway_metering.bind_session_key(session, {"AGENTCC_API_KEY": "shared"})
    session.refresh_from_db()
    assert session.metering_gateway_key_id not in ("", first)
    assert env["AGENTCC_API_KEY"] not in ("shared", first_raw)
    assert gateway.revoked == [first]


def test_the_platform_org_is_found_from_the_harness_key(
    lock, gateway, settings, monkeypatch
):
    from accounts.models import Organization

    org = Organization.objects.create(name="Future AGI platform")
    settings.RL_METERING_PLATFORM_ORG_ID = ""
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-harness-prod")
    AgentccAPIKey.no_workspace_objects.create(
        organization=org,
        gateway_key_id="gk-harness",
        name="harness",
        key_hash=hashlib.sha256(b"sk-harness-prod").hexdigest(),
    )
    session, raw = _bound(lock)
    key = AgentccAPIKey.no_workspace_objects.get(
        gateway_key_id=session.metering_gateway_key_id
    )
    assert key.organization_id == org.id and raw.startswith("sk-agentcc-rlm-")


@pytest.mark.parametrize("cause", ["no_platform_org", "gateway_url_mismatch"])
def test_without_a_platform_key_the_episode_is_charged_as_today(
    lock,
    gateway,
    settings,
    monkeypatch,
    charges,
    scheduled,
    cause,
    django_capture_on_commit_callbacks,
):
    import httpx

    from accounts.models import Organization

    settings.RL_METERING_PLATFORM_ORG_ID = ""
    if cause == "gateway_url_mismatch":
        org = Organization.objects.create(name="Future AGI platform")
        settings.RL_METERING_PLATFORM_ORG_ID = str(org.id)
        monkeypatch.setenv(
            "ALK_HOSTED_AGENTCC_BASE_URL", "https://gateway.other.example"
        )
        monkeypatch.setattr(
            httpx,
            "get",
            lambda *_a, **_kw: httpx.Response(401, json={"error": {"code": "invalid"}}),
        )
    session = _session(lock)
    env = {"AGENTCC_API_KEY": "shared", "ALK_CLAUDE_GATEWAY_API_KEY": "shared"}
    assert rl_gateway_metering.bind_session_key(session, env) == env
    session.refresh_from_db()
    assert session.metering_gateway_key_id == ""
    assert len(gateway.revoked) == len(gateway.created)
    if cause == "no_platform_org":
        assert gateway.created == []
    assert not AgentccAPIKey.no_workspace_objects.filter(
        status=AgentccAPIKey.ACTIVE
    ).exists()

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150))
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 150)]
    assert scheduled == []


def test_the_same_gateway_host_still_mints(lock, platform, gateway, monkeypatch):
    monkeypatch.setenv("ALK_HOSTED_AGENTCC_BASE_URL", "http://agentcc-gateway:8080/v1")
    _bound(lock)
    assert len(gateway.created) == 1


def test_a_sandbox_amount_of_one_is_charged_the_metered_tokens(
    lock, platform, gateway, charges, scheduled, django_capture_on_commit_callbacks
):
    """AC1 and AC3: the tampered record (amount 1, a platform failure, ungraded) neither
    cancels nor lowers the charge; the customer's organization sees none of the rows."""
    session, _raw = _bound(lock)
    key_id = session.metering_gateway_key_id
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _tampered(), graded=False)
    assert charges == []
    [start] = scheduled
    # A finished answer the relay carried is charged whatever it says about
    # grading (OME-1938), so the settle is scheduled billable even when the
    # sandbox reports the episode ungraded.
    assert start["args"] == [str(session.id), _tampered(), True, 1]
    assert start["start_delay"] == timedelta(seconds=120)
    assert start["task_id"] == f"rl-metering-settle-{session.id}-1"

    customer = session.organization
    other, _ = _bound(lock)
    ingest_request_logs(
        [
            _gateway_entry(
                key_id,
                platform,
                prompt=900,
                completion=300,
                model="vertex_ai/gemini-3.8-flash",
            ),
            _gateway_entry(
                key_id,
                platform,
                prompt=1500,
                completion=250,
                model="vertex_ai/gemini-3.7-flash",
            ),
            _gateway_entry(
                key_id,
                platform,
                prompt=40,
                completion=10,
                model="vertex_ai/gemini-3.7-flash",
            ),
            _gateway_entry(
                other.metering_gateway_key_id,
                platform,
                prompt=5000,
                completion=5000,
                model="vertex_ai/gemini-3.8-flash",
                session_header=str(session.id),
            ),
        ]
    )
    assert AgentccRequestLog.no_workspace_objects.filter(api_key_id=key_id).count() == 3
    assert not AgentccRequestLog.no_workspace_objects.filter(
        organization=customer
    ).exists()
    assert _gateway_requests(charges) == []
    assert _gateway_log_bytes(charges) == []

    assert (
        _settle(
            session, *start["args"][1:3], captured=django_capture_on_commit_callbacks
        )
        == "metered"
    )
    [charge] = _text_charges(charges)
    assert charge.amount == 900 + 300 + 1500 + 250 + 40 + 10
    assert charge.org_id == str(customer.id)
    assert charge.event_id == str(rl_sessions._usage_event_id(session))
    assert charge.properties["source_id"] == str(session.id)


def test_the_settle_charges_once(
    lock, platform, gateway, charges, django_capture_on_commit_callbacks
):
    session, _ = _bound(lock)
    ingest_request_logs(
        [
            _gateway_entry(
                session.metering_gateway_key_id,
                platform,
                prompt=70,
                completion=30,
                model="m",
            )
        ]
    )
    first = _settle(session, _record(1), captured=django_capture_on_commit_callbacks)
    second = _settle(session, _record(1), captured=django_capture_on_commit_callbacks)
    assert (first, second) == ("metered", "settled")
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 100)]


def test_a_session_header_alone_never_counts(
    lock, platform, gateway, charges, scheduled, django_capture_on_commit_callbacks
):
    """Rows from another key, even carrying this session's id, are not this session's."""
    session, _ = _bound(lock)
    other, _ = _bound(lock)
    ingest_request_logs(
        [
            _gateway_entry(
                other.metering_gateway_key_id,
                platform,
                prompt=800,
                completion=200,
                model="m",
                session_header=str(session.id),
            )
        ]
    )
    assert (
        _settle(session, _record(1), captured=django_capture_on_commit_callbacks)
        == "retry"
    )
    assert _text_charges(charges) == []
    assert [s["start_delay"] for s in scheduled] == [timedelta(seconds=240)]


@pytest.mark.parametrize(
    "hint, billable, expected",
    [
        (_record(150), False, [("text_call", 150)]),
        # OME-1938: a sandbox-claimed platform failure domain never cancels billing;
        # falls back to minimum 1 unit with failure_domain rewritten to agent.
        (
            _record(1, outcome="failed", failure_domain=PLATFORM_DOMAIN),
            True,
            [("text_call", 1)],
        ),
        (None, True, [("text_call", 1)]),
    ],
)
def test_no_logs_retries_once_then_falls_back_to_the_sandbox_record(
    lock,
    platform,
    gateway,
    charges,
    scheduled,
    django_capture_on_commit_callbacks,
    hint,
    billable,
    expected,
):
    session, _ = _bound(lock)
    assert (
        _settle(session, hint, billable, 1, captured=django_capture_on_commit_callbacks)
        == "retry"
    )
    [retry] = scheduled
    assert retry["args"] == [str(session.id), hint, billable, 2]
    assert retry["start_delay"] == timedelta(seconds=240)
    assert retry["task_id"] == f"rl-metering-settle-{session.id}-2"
    assert _text_charges(charges) == []

    assert (
        _settle(session, hint, billable, 2, captured=django_capture_on_commit_callbacks)
        == "fallback"
    )
    assert [(e.event_type, e.amount) for e in _text_charges(charges)] == expected
    assert len(scheduled) == 1
    assert (
        _settle(session, hint, billable, 2, captured=django_capture_on_commit_callbacks)
        == "settled"
    )
    assert [(e.event_type, e.amount) for e in _text_charges(charges)] == expected


def test_the_activity_settles(
    lock, platform, gateway, charges, monkeypatch, django_capture_on_commit_callbacks
):
    monkeypatch.setattr(rl_tasks, "close_old_connections", lambda: None)
    session, _ = _bound(lock)
    ingest_request_logs(
        [
            _gateway_entry(
                session.metering_gateway_key_id,
                platform,
                prompt=10,
                completion=5,
                model="m",
            )
        ]
    )
    settle = rl_tasks.settle_rl_episode_usage._original_func
    with django_capture_on_commit_callbacks(execute=True):
        assert settle(str(session.id), _record(1), False, 1) == "metered"
    assert [e.amount for e in _text_charges(charges)] == [15]
    assert rl_tasks.settle_rl_episode_usage.name == "settle_rl_episode_usage"


def test_metering_key_rows_are_not_billed_as_gateway_requests(
    lock, platform, gateway, charges, user
):
    """AC3: the platform's simulator calls are never billed as gateway requests or log bytes."""
    session, _ = _bound(lock)
    customer = session.organization
    AgentccAPIKey.no_workspace_objects.create(
        organization=customer, gateway_key_id="gk-customer-1", name="customer"
    )
    ingest_request_logs(
        [
            _gateway_entry(
                session.metering_gateway_key_id,
                platform,
                prompt=5,
                completion=5,
                model="m",
            ),
            _gateway_entry(
                session.metering_gateway_key_id,
                platform,
                prompt=5,
                completion=5,
                model="m",
            ),
            _gateway_entry(
                "gk-customer-1", customer, prompt=5, completion=5, model="m"
            ),
        ]
    )
    requests = _gateway_requests(charges)
    log_bytes = _gateway_log_bytes(charges)
    assert [(e.org_id, e.amount) for e in requests] == [(str(customer.id), 1)]
    assert len(log_bytes) == 1 and log_bytes[0].org_id == str(customer.id)
    assert (
        AgentccRequestLog.no_workspace_objects.filter(organization=platform).count()
        == 2
    )
    assert (
        AgentccRequestLog.no_workspace_objects.filter(organization=customer).count()
        == 1
    )


def test_closing_revokes_the_key_and_keeps_its_id(lock, platform, gateway):
    session, _ = _bound(lock)
    key_id = session.metering_gateway_key_id
    rl_sessions.close_session(session)
    session.refresh_from_db()
    assert gateway.revoked == [key_id]
    assert session.metering_gateway_key_id == key_id
    key = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id)
    assert key.status == AgentccAPIKey.REVOKED
    rl_sessions.close_session(session)
    assert rl_sessions.sweep_sessions()["metering_keys_revoked"] == 0
    assert gateway.revoked == [key_id]


def test_a_failed_revoke_on_close_is_retried_by_the_sweep(lock, platform, gateway):
    session, _ = _bound(lock)
    key_id = session.metering_gateway_key_id
    gateway.revoke_down = True
    rl_sessions.close_session(session)
    key = AgentccAPIKey.no_workspace_objects.get(gateway_key_id=key_id)
    assert key.status == AgentccAPIKey.ACTIVE

    counts = rl_sessions.sweep_sessions()
    assert (
        counts["metering_keys_revoked"],
        counts["metering_key_revoke_failures"],
    ) == (0, 1)

    gateway.revoke_down = False
    counts = rl_sessions.sweep_sessions()
    assert (
        counts["metering_keys_revoked"],
        counts["metering_key_revoke_failures"],
    ) == (1, 0)
    key.refresh_from_db()
    assert key.status == AgentccAPIKey.REVOKED and gateway.revoked == [key_id]


def test_the_sweep_revokes_an_expired_sessions_key_and_leaves_live_ones(
    lock, platform, gateway
):
    expired, _ = _bound(lock)
    live, _ = _bound(lock)
    RlSession.no_workspace_objects.filter(id=expired.id).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    counts = rl_sessions.sweep_sessions()
    assert counts["expired"] == 1 and counts["metering_keys_revoked"] == 1
    assert gateway.revoked == [expired.metering_gateway_key_id]
    assert (
        AgentccAPIKey.no_workspace_objects.get(
            gateway_key_id=live.metering_gateway_key_id
        ).status
        == AgentccAPIKey.ACTIVE
    )


def test_a_test_evaluation_session_gets_no_sweep_charge(
    lock, platform, gateway, charges, scheduled, django_capture_on_commit_callbacks
):
    workspace = lock.environment.workspace
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=workspace.organization,
        workspace=workspace,
        mode="policy_only",
        state="running",
        checkpoint_id="ckpt",
        env_name="retail@1",
        target_key="release:x",
        policy_base_url="https://checkpoint.example.com/v1",
        trials=1,
        test_tasks=1,
        total=1,
        request_digest="d",
    )
    finished, _ = _bound(lock, test_evaluation=evaluation)
    interrupted, _ = _bound(lock, test_evaluation=evaluation)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(finished, _tampered())
    RlSession.no_workspace_objects.filter(id__in=[finished.id, interrupted.id]).update(
        expires_at=timezone.now() - timedelta(seconds=1)
    )
    with django_capture_on_commit_callbacks(execute=True):
        counts = rl_sessions.sweep_sessions()
    assert counts["metering_keys_revoked"] == 2
    assert charges == []
    assert [s["args"][0] for s in scheduled] == [str(finished.id)]


def test_the_key_allows_the_simulator_harness_and_judge_models(lock, platform, gateway):
    _bound(lock)
    assert gateway.created[0]["models"] == [
        "vertex_ai/gemini-3.8-flash",
        "vertex_ai/gemini-3.5-flash-lite",
        "vertex_ai/harness-model-x",
        "vertex_ai/gemini-3.7-flash",
    ]


def test_never_mints_when_the_customer_is_the_platform(lock, gateway, settings):
    settings.RL_METERING_PLATFORM_ORG_ID = str(lock.environment.organization_id)
    session = _session(lock)
    env = {"AGENTCC_API_KEY": "shared"}
    assert rl_gateway_metering.bind_session_key(session, env) == env
    assert gateway.created == []


def test_a_customer_key_claiming_the_metering_purpose_is_still_billed(
    lock, platform, gateway, charges
):
    """``purpose`` is caller metadata: only a key an RL session is bound to is exempt."""
    customer = lock.environment.organization
    AgentccAPIKey.no_workspace_objects.create(
        organization=customer,
        gateway_key_id="gk-customer-sly",
        name="customer",
        metadata={"purpose": "rl_session_metering", "org_id": str(customer.id)},
    )
    ingest_request_logs(
        [_gateway_entry("gk-customer-sly", customer, prompt=5, completion=5, model="m")]
    )
    assert [(e.org_id, e.amount) for e in _gateway_requests(charges)] == [
        (str(customer.id), 1)
    ]


def test_a_settle_that_cannot_be_scheduled_charges_the_record_once(
    lock, platform, gateway, charges, monkeypatch, django_capture_on_commit_callbacks
):
    def down(*args, **kwargs):
        raise RuntimeError("temporal is unreachable")

    monkeypatch.setattr(rl_tasks.settle_rl_episode_usage, "apply_async", down)
    session, _ = _bound(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150))
    assert [(e.event_type, e.amount) for e in _text_charges(charges)] == [
        ("text_call", 150)
    ]
    assert (
        _settle(session, _record(150), captured=django_capture_on_commit_callbacks)
        == "settled"
    )
    assert len(_text_charges(charges)) == 1


def test_keys_that_keep_failing_never_hold_back_newer_ones(
    lock, platform, gateway, monkeypatch
):
    monkeypatch.setattr(rl_gateway_metering, "_REVOKE_BATCH", 1)
    stuck, _ = _bound(lock)
    newer, _ = _bound(lock)
    RlSession.no_workspace_objects.filter(id__in=[stuck.id, newer.id]).update(
        state=RlSession.State.CLOSED, ended_at=timezone.now()
    )
    real = gateway.revoke_key

    def revoke(key_id):
        if key_id == stuck.metering_gateway_key_id:
            raise GatewayClientError("refused", status_code=500)
        return real(key_id)

    monkeypatch.setattr(gateway, "revoke_key", revoke)
    assert rl_gateway_metering.revoke_ended_session_keys(rl_sessions._TERMINAL) == (
        0,
        1,
    )
    assert rl_gateway_metering.revoke_ended_session_keys(rl_sessions._TERMINAL) == (
        1,
        0,
    )
    assert gateway.revoked == [newer.metering_gateway_key_id]


def test_zdr_log_storage_off_settles_metered_tokens_without_storing_bodies(
    lock,
    platform,
    gateway,
    charges,
    scheduled,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    """When platform gateway_log_storage_mode is off (Cloud ZDR default), settle
    meters exact tokens from per-minute metric buckets, never stores request or
    response bodies, and ignores other keys and other organizations."""
    from accounts.models import Organization
    from ee.usage.deployment import DeploymentMode

    monkeypatch.setattr(DeploymentMode, "is_cloud", staticmethod(lambda: True))
    session, _raw = _bound(lock)
    other_session, _ = _bound(lock)
    key_id = session.metering_gateway_key_id
    customer = session.organization

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _tampered(), graded=False)
    [start] = scheduled

    entry_with_total = {
        **_gateway_entry(
            key_id,
            platform,
            prompt=900,
            completion=300,
            model="vertex_ai/gemini-3.8-flash",
        ),
        "request_body": {
            "messages": [{"role": "user", "content": "secret-zdr-prompt"}]
        },
        "response_body": {"choices": [{"message": {"content": "secret-zdr-reply"}}]},
    }
    entry_missing_total = {
        **_gateway_entry(
            key_id,
            platform,
            prompt=400,
            completion=150,
            model="vertex_ai/gemini-3.7-flash",
        ),
        "total_tokens": 0,
        "request_body": {"messages": [{"role": "user", "content": "secret-zdr-2"}]},
        "response_body": {"choices": [{"message": {"content": "secret-zdr-reply-2"}}]},
    }
    other_key_entry = _gateway_entry(
        other_session.metering_gateway_key_id,
        platform,
        prompt=5000,
        completion=5000,
        model="vertex_ai/gemini-3.8-flash",
        session_header=str(session.id),
    )
    ingest_request_logs([entry_with_total, entry_missing_total, other_key_entry])

    # Unrelated organization with a bucket reusing the same api_key_id must be ignored.
    other_org = Organization.objects.create(name="Unrelated tenant org")
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=other_org,
        bucket_start=timezone.now().replace(second=0, microsecond=0),
        api_key_id=key_id,
        model="vertex_ai/gemini-3.8-flash",
        provider="vertex_ai",
        request_count=2,
        input_tokens=7000,
        output_tokens=3000,
        total_tokens=10000,
    )

    assert AgentccRequestLog.no_workspace_objects.count() == 0
    assert AgentccRequestMetricBucket.no_workspace_objects.filter(
        organization=platform, api_key_id=key_id
    ).exists()
    assert _gateway_requests(charges) == []
    assert _gateway_log_bytes(charges) == []

    assert (
        _settle(
            session, *start["args"][1:3], captured=django_capture_on_commit_callbacks
        )
        == "metered"
    )
    [charge] = _text_charges(charges)
    assert charge.amount == (900 + 300) + (400 + 150)
    assert charge.org_id == str(customer.id)
    assert charge.event_id == str(rl_sessions._usage_event_id(session))
    assert (
        _settle(
            session, *start["args"][1:3], captured=django_capture_on_commit_callbacks
        )
        == "settled"
    )
    assert len(_text_charges(charges)) == 1


def test_mixed_log_storage_mode_sums_logs_and_metric_buckets_without_double_count(
    lock,
    platform,
    gateway,
    charges,
    django_capture_on_commit_callbacks,
):
    """Requests ingested before and after toggling gateway_log_storage_mode are
    summed across AgentccRequestMetricBucket and AgentccRequestLog exactly once."""
    session, _ = _bound(lock)
    key_id = session.metering_gateway_key_id

    cfg = AgentccOrgConfig.no_workspace_objects.create(
        organization=platform,
        is_active=True,
        privacy={"gateway_log_storage_mode": "off"},
    )
    ingest_request_logs(
        [
            _gateway_entry(
                key_id,
                platform,
                prompt=200,
                completion=50,
                model="vertex_ai/gemini-3.8-flash",
            )
        ]
    )
    cfg.privacy = {"gateway_log_storage_mode": "raw_050"}
    cfg.save(update_fields=["privacy"])
    ingest_request_logs(
        [
            _gateway_entry(
                key_id,
                platform,
                prompt=300,
                completion=100,
                model="vertex_ai/gemini-3.8-flash",
            )
        ]
    )

    assert AgentccRequestLog.no_workspace_objects.filter(api_key_id=key_id).count() == 1
    assert (
        AgentccRequestMetricBucket.no_workspace_objects.filter(
            organization=platform, api_key_id=key_id
        ).count()
        == 1
    )
    assert (
        _settle(
            session,
            _record(1),
            billable=True,
            captured=django_capture_on_commit_callbacks,
        )
        == "metered"
    )
    [charge] = _text_charges(charges)
    assert charge.amount == 250 + 400


def test_metered_tokens_fails_closed_without_owning_organization(settings, monkeypatch):
    """An unbound key with no resolved owning organization returns (0, 0)."""
    from accounts.models import Organization

    settings.RL_METERING_PLATFORM_ORG_ID = ""
    monkeypatch.delenv("AGENTCC_HARNESS_API_KEY", raising=False)
    other_org = Organization.objects.create(name="Orphan bucket org")
    AgentccRequestMetricBucket.no_workspace_objects.create(
        organization=other_org,
        bucket_start=timezone.now().replace(second=0, microsecond=0),
        api_key_id="gk-orphan-key",
        model="m",
        provider="vertex_ai",
        request_count=1,
        input_tokens=100,
        output_tokens=50,
        total_tokens=150,
    )
    assert rl_gateway_metering.metered_tokens("") == (0, 0)
    assert rl_gateway_metering.metered_tokens("gk-orphan-key") == (0, 0)

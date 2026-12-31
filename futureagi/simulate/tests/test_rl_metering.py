"""RL training uses the simulation's own usage rules: the credit check is the simulation's check,
and a finished episode's charge is the sandbox's usage record, put on the billing rail as a
simulation call's is."""

import json
from typing import Any

import pytest
from django.utils import timezone

from simulate.models import RlSession
from simulate.services import harness_usage, rl_sessions
from simulate.tests.test_rl_front_door import (  # noqa: F401 - fixtures
    BASE,
    ENV,
    STREAM,
    _sse,
    provider,
    versioning_on,
)

pytestmark = pytest.mark.django_db

_REFUSED = {
    "allowed": False,
    "reason": "Your credits are used up.",
    "error_code": "FREE_TIER_LIMIT",
}


@pytest.fixture(autouse=True)
def _explicit_integration_encryption_key(settings):
    from cryptography.fernet import Fernet

    settings.INTEGRATION_ENCRYPTION_KEY = Fernet.generate_key().decode()
    settings.INTEGRATION_ENCRYPTION_KEY_EPHEMERAL = False


@pytest.fixture
def out_of_credits(monkeypatch):
    """The organization's plan refuses a call, as the usage service answers it."""
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(
        harness_usage, "check_harness_action", lambda organization_id, action: _REFUSED
    )
    monkeypatch.setattr(
        rl_sessions, "check_harness_action", lambda organization_id, action: _REFUSED
    )


@pytest.fixture
def charges(monkeypatch):
    emitted: list[dict[str, Any]] = []
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False, raising=False)
    monkeypatch.setattr("tfc.ee_gating.is_oss", lambda: False)
    monkeypatch.setattr("ee.usage.services.emitter.emit", emitted.append)
    return emitted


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


def _finished(session, usage, graded=True, reward=1.0):
    answer = {
        "ok": True,
        "output": {
            "blocks": [],
            "reward": reward if graded else None,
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


def _session(lock):
    return RlSession.no_workspace_objects.create(
        organization=lock.environment.organization,
        workspace=lock.environment.workspace,
        locked_version=lock,
        sandbox_token="t",
        last_seen_at=timezone.now(),
        expires_at=timezone.now(),
        task="refund-within-window",
    )


def test_out_of_credits_is_refused_at_open_and_makes_no_session(
    trainer, lock, out_of_credits
):
    response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV, **STREAM)
    assert response.status_code == 402
    body = json.loads(response.content)
    assert (body["error"], body["retryable"]) == ("out_of_credits", False)
    assert not RlSession.no_workspace_objects.exists()


def test_a_lock_refused_by_the_simulations_own_check_is_402(trainer, lock, monkeypatch):
    """With a lock, the simulation's ``require_harness_call_usage`` on the environment's job
    decides; its refusal reaches the trainer as 402 out_of_credits, not retryable."""
    from ee.usage.exceptions import UsageLimitExceeded
    from ee.usage.schemas.events import CheckResult

    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)

    def refuse(job):
        assert job.id == lock.environment.id
        raise UsageLimitExceeded(
            CheckResult(allowed=False, reason="Your credits are used up.")
        )

    monkeypatch.setattr(rl_sessions, "require_harness_call_usage", refuse)
    response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV, **STREAM)
    assert response.status_code == 402
    body = json.loads(response.content)
    assert (body["error"], body["retryable"]) == ("out_of_credits", False)
    assert "Your credits are used up." in body["message"]
    assert not RlSession.no_workspace_objects.exists()


def test_a_voice_environment_is_refused_at_open(trainer, lock, monkeypatch):
    """RL episodes are chat, so a voice environment is refused before anything is checked or
    made, as train-my-model refuses it."""
    import simulate.services.hosted_harness as hosted_harness

    monkeypatch.setattr(
        hosted_harness, "_resolve_scenario_modality", lambda job, scenario: "voice"
    )
    response = trainer.post(f"{BASE}/create_session", HTTP_X_DEPLOYMENT=ENV, **STREAM)
    assert response.status_code == 422
    assert json.loads(response.content)["error"] == "environment_not_chat"
    assert not RlSession.no_workspace_objects.exists()


def test_a_ready_environment_is_checked_on_the_chat_rail(monkeypatch):
    asked: list[str] = []

    def check(organization_id, action):
        asked.append(action)
        return {"allowed": True}

    monkeypatch.setattr(rl_sessions, "check_harness_action", check)
    rl_sessions.require_rl_usage(None, "org-1")
    assert asked == ["text_call"]


def test_a_finished_episode_puts_the_sandboxs_record_on_the_rail_once(
    lock, charges, django_capture_on_commit_callbacks
):
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150))
    with django_capture_on_commit_callbacks(execute=True):
        # The terminal answer replayed: the record is already finished, so nothing more is charged.
        _finished(session, _record(150))
    assert len(charges) == 1
    event = charges[0]
    assert (event.event_type, event.amount, event.org_id) == (
        "text_call",
        150,
        str(lock.environment.organization_id),
    )
    assert (
        event.properties["source"],
        event.properties["scenario_key"],
        event.properties["funding"],
        event.properties["outcome"],
    ) == ("rl_session", "refund-within-window", "platform", "completed")


def test_a_second_terminal_answer_keeps_the_first_reward_and_charges_once(
    lock, charges, django_capture_on_commit_callbacks
):
    """A trainer that finishes, then sends a better terminal answer, keeps the first result."""
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150), reward=0.0)
    first = RlSession.no_workspace_objects.get(id=session.id)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150), reward=1.0)
    after = RlSession.no_workspace_objects.get(id=session.id)
    assert (after.reward, after.finished_at) == (0.0, first.finished_at)
    assert len(charges) == 1


def test_ungraded_no_record_or_nothing_used_is_charged_one_unit(
    lock, charges, django_capture_on_commit_callbacks
):
    """The sandbox runs the customer's code, so it cannot make a finished episode free."""
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), None, graded=False)
        _finished(_session(lock), _record(0), graded=False)
    assert [(e.event_type, e.amount) for e in charges] == [
        ("text_call", 1),
        ("text_call", 1),
    ]


def test_a_replaced_zero_keeps_a_customer_funded_record_as_customer_funded(
    lock, charges, django_capture_on_commit_callbacks
):
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), _record(0, funding="customer"), graded=False)
    assert [(e.amount, e.properties["funding"]) for e in charges] == [(1, "customer")]


def test_judge_only_or_zero_simulator_tokens_charges_once_when_graded(
    lock, charges, django_capture_on_commit_callbacks
):
    """Once a judge call ran, a judge-only episode or 0 simulator tokens still charges,
    and a sandbox-claimed platform failure domain cannot waive billing."""
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    domain = sorted(PLATFORM_FAILURE_DOMAINS)[0]
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), None, graded=True)
        _finished(_session(lock), _record(0), graded=True)
        _finished(
            _session(lock),
            _record(0, outcome="failed", failure_domain=domain),
            graded=True,
        )
    assert [(e.event_type, e.amount) for e in charges] == [
        ("text_call", 1),
        ("text_call", 1),
        ("text_call", 1),
    ]


def test_a_platform_failure_is_not_charged(
    lock, charges, django_capture_on_commit_callbacks
):
    """Only a server-observed platform failure waives billing. A platform failure_domain
    in the sandbox's record cannot cancel the charge; the failure is the agent's."""
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    domain = sorted(PLATFORM_FAILURE_DOMAINS)[0]
    with django_capture_on_commit_callbacks(execute=True):
        _finished(_session(lock), _record(150, outcome="failed", failure_domain=domain))
    assert len(charges) == 1
    assert charges[0].amount == 150
    assert charges[0].properties["failure_domain"] == "agent"

    charges.clear()
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions._emit_episode_usage(
            _session(lock),
            _record(150, outcome="failed", failure_domain=domain),
            billable=True,
            server_platform_failure=True,
        )
    assert charges == []

    charges.clear()
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions._emit_episode_usage(
            _session(lock),
            _record(150, outcome="failed", failure_domain=domain),
            billable=True,
            server_platform_failure=True,
        )
    assert charges == []


def test_funding_outcome_and_domain_come_from_the_record(
    lock, charges, django_capture_on_commit_callbacks
):
    """A customer-funded call that failed on the agent's side is charged as the record says."""
    with django_capture_on_commit_callbacks(execute=True):
        _finished(
            _session(lock),
            _record(80, funding="customer", outcome="failed", failure_domain="agent"),
        )
    assert len(charges) == 1
    event = charges[0]
    assert (event.event_type, event.amount) == ("text_call", 80)
    assert (
        event.properties["funding"],
        event.properties["outcome"],
        event.properties["failure_domain"],
    ) == ("customer", "failed", "agent")


@pytest.mark.parametrize(
    "bad",
    [
        {"action": "voice_call"},
        {"action": "agent_fix"},
        {"amount": 150.7},
        {"amount": -5},
        {"action": None},
        {"funding": "someone"},
        {"outcome": "failed"},
    ],
    ids=[
        "voice",
        "unknown-action",
        "fractional",
        "negative",
        "no-action",
        "funding",
        "no-domain",
    ],
)
def test_a_record_the_simulations_serializer_refuses_charges_nothing_and_never_raises(
    lock, charges, django_capture_on_commit_callbacks, bad
):
    """A malformed sandbox record never raises; when the episode was graded,
    server-authoritative billing still records the minimum charge."""
    record = {**_record(150), **bad}
    if "action" in bad and bad["action"] is None:
        record.pop("action")
    session = _session(lock)
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, record)
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 1)]
    session.refresh_from_db()
    assert session.finished_at is not None


def test_cleaning_up_a_sandbox_charges_nothing(
    lock, charges, monkeypatch, django_capture_on_commit_callbacks
):
    """Only the sandbox's own record on a finished episode bills; the sweep never does."""
    session = _session(lock)
    RlSession.no_workspace_objects.filter(id=session.id).update(
        state=RlSession.State.CLOSED, ended_at=timezone.now(), provider_ref="sbx-1"
    )
    monkeypatch.setattr(
        rl_sessions, "_delete_sandbox", lambda session_id, **_kwargs: True
    )
    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions.sweep_sessions()
    assert charges == []


@pytest.fixture
def sandboxes(request):
    """The fake sandbox provider, under a name that does not shadow the imported fixture."""
    return request.getfixturevalue("provider")


def test_the_relay_charges_a_finished_episode(
    trainer, lock, sandboxes, charges, django_capture_on_commit_callbacks
):
    """Through the trainer's own calls: the terminal answer streamed back is what charges."""
    from simulate.tests.test_rl_front_door import _call, _content, _create, _open

    sid = _open(trainer)
    _create(trainer, sid, {"split": "train", "index": 0})
    sandboxes.server.usage = 120
    with django_capture_on_commit_callbacks(execute=True):
        response = _call(
            trainer, "post", "/call", sid, {"name": "end_conversation", "input": {}}
        )
        _content(response)  # read the stream to its end, as a trainer does
    assert [(e.event_type, e.amount) for e in charges] == [("text_call", 120)]


def test_sandbox_cannot_evade_billing_by_forging_graded_false_after_gateway_calls(
    lock, charges, django_capture_on_commit_callbacks
):
    """AC1: When platform-side AgentccRequestLog recorded LLM calls for the session,
    a malicious sandbox returning graded=False and omitting futureagi_usage is
    still billed for the authoritative gateway token usage."""
    from agentcc.models.request_log import AgentccRequestLog

    session = _session(lock)
    AgentccRequestLog.no_workspace_objects.create(
        organization=session.organization,
        workspace=session.workspace,
        request_id=f"req-{session.id}-1",
        session_id=str(session.id),
        model="gpt-4o-mini",
        total_tokens=4200,
    )
    AgentccRequestLog.no_workspace_objects.create(
        organization=session.organization,
        workspace=session.workspace,
        request_id=f"req-{session.id}-2",
        session_id=str(session.id),
        model="gpt-4o-mini",
        total_tokens=1800,
    )

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, None, graded=False)

    assert len(charges) == 1
    event = charges[0]
    assert (event.event_type, event.amount) == ("text_call", 6000)
    assert event.properties["funding"] == "platform"
    assert event.properties["metering_source"] == "gateway_ledger"
    assert event.properties["gateway_request_count"] == 2
    assert event.properties["gateway_total_tokens"] == 6000


def test_sandbox_cannot_underreport_amount_or_forge_customer_funding_on_ephemeral_key(
    lock, charges, django_capture_on_commit_callbacks
):
    """AC1: Sandbox reporting amount=1 and funding='customer' cannot override
    authoritative gateway logs attributed to the session's ephemeral key."""
    from agentcc.models.request_log import AgentccRequestLog

    session = _session(lock)
    key_id = f"ephem-key-{session.id}"
    rl_sessions._remember_rl_gateway_key_id(session.id, key_id)
    try:
        AgentccRequestLog.no_workspace_objects.create(
            organization=session.organization,
            workspace=session.workspace,
            request_id=f"req-ephem-{session.id}",
            api_key_id=key_id,
            model="gpt-4o",
            total_tokens=12400,
        )

        with django_capture_on_commit_callbacks(execute=True):
            _finished(session, _record(1, funding="customer"), graded=True)

        assert len(charges) == 1
        event = charges[0]
        assert event.amount == 12400
        assert event.properties["funding"] == "platform"
        assert event.properties["metering_source"] == "gateway_ledger"
    finally:
        rl_sessions._forget_rl_gateway_key_id(session.id)


def test_aborted_sandbox_with_gateway_calls_is_still_billed_via_interrupted_usage(
    lock, charges, django_capture_on_commit_callbacks
):
    """AC1: A sandbox that executes gateway calls and hangs/exits without sending
    a terminal finished=True SSE event is still billed on teardown."""
    from agentcc.models.request_log import AgentccRequestLog

    session = _session(lock)
    AgentccRequestLog.no_workspace_objects.create(
        organization=session.organization,
        workspace=session.workspace,
        request_id=f"req-abort-{session.id}",
        session_id=str(session.id),
        model="gpt-4o-mini",
        total_tokens=3100,
    )

    with django_capture_on_commit_callbacks(execute=True):
        rl_sessions.emit_interrupted_usage(session)

    assert len(charges) == 1
    assert charges[0].amount == 3100
    assert charges[0].properties["metering_source"] == "gateway_ledger"


def test_server_recorded_moves_prevent_zero_billing_even_when_sandbox_sets_graded_false(
    lock, charges, django_capture_on_commit_callbacks
):
    """AC1: Prior server-observed moves establish a minimum floor even if the
    sandbox omits futureagi_usage and claims graded=False."""
    session = _session(lock)
    RlSession.no_workspace_objects.filter(id=session.id).update(
        moves=[
            {"tool": "say", "ok": True},
            {"tool": "lookup", "ok": True},
            {"tool": "say", "ok": True},
        ]
    )

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, None, graded=False)

    assert len(charges) == 1
    assert charges[0].amount == 3
    assert charges[0].properties["metering_source"] == "server_floor"


def test_server_recorded_platform_failure_waives_charge_via_session_state(
    lock, charges, django_capture_on_commit_callbacks
):
    """Only server-owned session failure state waives billing — never sandbox JSON."""
    session = _session(lock)
    RlSession.no_workspace_objects.filter(id=session.id).update(
        state=RlSession.State.FAILED,
        failure={"code": "boot_failed", "message": "infra error"},
    )
    session.refresh_from_db()
    assert rl_sessions._is_server_platform_failure(session) is True

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(150), graded=True)
    assert charges == []


def test_ephemeral_key_bind_includes_person_metadata_all_models_and_joins_on_api_key_id(
    lock, charges, monkeypatch, django_capture_on_commit_callbacks
):
    """Boot mints an ephemeral key in the platform organization, with the customer's
    organization and workspace as attribution, scoped to simulator, harness, and
    fallback models, matches strictly on platform-owned api_key_id (even if the
    sandbox spoofs x-agentcc-session-id), and revokes the key on teardown."""
    from datetime import timedelta

    from agentcc.models.request_log import AgentccRequestLog
    from agentcc.services.log_ingestion import _group_by_org
    from simulate.services import sandbox_ephemeral_key
    from simulate.services.sandbox_ephemeral_key import EphemeralSandboxKey

    session = _session(lock)
    captured_issue_kwargs: dict = {}
    revoked_runs: list[str] = []

    def _fake_issue(**kwargs):
        captured_issue_kwargs.update(kwargs)
        return EphemeralSandboxKey(
            run_id=kwargs["run_id"],
            key_id=f"gw-key-{session.id}",
            api_key="sk-ephem-secret-test",
            models=tuple(kwargs["models"]),
            expires_at=timezone.now() + timedelta(hours=1),
            max_spend_usd=25.0,
        )

    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "issue_platform_sandbox_key",
        _fake_issue,
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "revoke_ephemeral_sandbox_key",
        lambda *, run_id: revoked_runs.append(run_id) or True,
    )

    sim_env = {
        "AGENTCC_BASE_URL": "https://gateway.internal",
        "AGENTCC_API_KEY": "sk-shared-static",
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
        "SIMULATOR_LLM_FALLBACK_MODELS": "openai/gpt-4o-mini,anthropic/claude-haiku",
    }
    key_id = rl_sessions._bind_rl_ephemeral_gateway_key(session, sim_env)
    assert key_id == f"gw-key-{session.id}"
    assert sim_env["AGENTCC_API_KEY"] == "sk-ephem-secret-test"
    # Key is minted via platform org with customer org/workspace attribution
    assert captured_issue_kwargs["run_id"] == rl_sessions._rl_gateway_run_id(session.id)
    assert captured_issue_kwargs["customer_organization_id"] == str(
        session.organization_id
    )
    assert captured_issue_kwargs["customer_workspace_id"] == session.workspace_id
    assert captured_issue_kwargs["extra_metadata"] == {"rl_session_id": str(session.id)}
    # Full model list includes simulator, harness, and fallback models
    allowed_models = captured_issue_kwargs["models"]
    assert "vertex_ai/gemini-3.8-flash" in allowed_models
    assert "vertex_ai/gemini-3.7-flash" in allowed_models
    assert "openai/gpt-4o-mini" in allowed_models
    assert "anthropic/claude-haiku" in allowed_models

    # Pre-deploy in-flight keys logged under session.organization still resolve and join
    groups, unresolved, *_ = _group_by_org(
        [
            {
                "api_key_id": key_id,
                "metadata": {"org_id": str(session.organization_id)},
            }
        ]
    )
    assert unresolved == 0
    assert len(groups) == 1
    assert groups[0][0].id == session.organization_id

    # Sandbox spoofs a completely different session_id header, but api_key_id still joins!
    AgentccRequestLog.no_workspace_objects.create(
        organization=session.organization,
        workspace=session.workspace,
        request_id=f"req-keyid-{session.id}",
        api_key_id=key_id,
        session_id="spoofed-by-sandbox",
        model="vertex_ai/gemini-3.8-flash",
        total_tokens=2750,
    )

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(5, funding="customer"), graded=False)

    assert len(charges) == 1
    assert charges[0].amount == 2750
    assert charges[0].properties["funding"] == "platform"
    assert charges[0].properties["metering_source"] == "gateway_ledger"

    rl_sessions._revoke_rl_ephemeral_gateway_key(session.id)
    assert revoked_runs == [rl_sessions._rl_gateway_run_id(session.id)]
    assert rl_sessions._lookup_rl_gateway_key_id(session.id) is None


def test_bind_rl_ephemeral_gateway_key_mints_on_platform_org_not_customer_org(
    lock, monkeypatch
):
    """Regression test: RL session ephemeral keys must bind to the platform org
    (platform_funded + speech_relay) with customer org attribution, not the
    customer org, so simulator LLM calls succeed when the customer org has no
    BYOK provider configured."""
    import uuid

    from agentcc.services.key_metadata import (
        KEY_BILLING_METADATA,
        PLATFORM_FUNDED_BILLING,
        PLATFORM_SPEECH_RELAY,
    )
    from simulate.services import sandbox_ephemeral_key

    session = _session(lock)
    platform_org_id = str(uuid.uuid4())
    assert platform_org_id != str(session.organization_id)

    captured_create: dict = {}

    class _FakeAdminClient:
        def create_key(
            self, *, name, owner, models, metadata, expires_at, key_type=None
        ):
            captured_create.update(
                {
                    "name": name,
                    "owner": owner,
                    "models": models,
                    "metadata": dict(metadata),
                    "expires_at": expires_at,
                    "key_type": key_type,
                }
            )
            return {"id": f"gw-platform-key-{session.id}", "key": "sk-platform-test"}

    monkeypatch.setattr(sandbox_ephemeral_key, "_ephemeral_keys_enabled", lambda: True)
    monkeypatch.setattr(
        sandbox_ephemeral_key, "_resolve_platform_org_id", lambda: platform_org_id
    )
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_acquire_gateway_admin_client",
        lambda _run_id: _FakeAdminClient(),
    )

    sim_env = {
        "AGENTCC_BASE_URL": "https://gateway.internal",
        "AGENTCC_API_KEY": "sk-shared-static",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
    }
    key_id = rl_sessions._bind_rl_ephemeral_gateway_key(session, sim_env)

    assert key_id == f"gw-platform-key-{session.id}"
    assert sim_env["AGENTCC_API_KEY"] == "sk-platform-test"
    assert captured_create["key_type"] == "platform_sandbox"
    meta = captured_create["metadata"]
    assert meta["org_id"] == platform_org_id
    assert meta["org_id"] != str(session.organization_id)
    assert meta[KEY_BILLING_METADATA] == PLATFORM_FUNDED_BILLING
    assert meta[PLATFORM_SPEECH_RELAY] == "true"
    assert meta["customer_org_id"] == str(session.organization_id)
    assert meta["customer_workspace_id"] == str(session.workspace_id)
    assert meta["organization_id"] == str(session.organization_id)
    assert meta["rl_session_id"] == str(session.id)


def test_rl_session_keeps_the_shared_key_when_no_platform_org_resolves(
    lock, settings, monkeypatch
):
    """A self-hosted install whose sandboxes call a remote gateway has no platform
    organization of its own. A key minted on the local gateway is unknown to the
    remote one, so the session keeps the configured shared key."""
    from simulate.services import sandbox_ephemeral_key

    settings.CLOUD_DEPLOYMENT = ""
    settings.RL_METERING_PLATFORM_ORG_ID = ""
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "sk-remote-virtual-key")
    monkeypatch.delenv("AGENTCC_REQUIRE_EPHEMERAL_SANDBOX_KEY", raising=False)
    monkeypatch.delenv("AGENTCC_SANDBOX_EPHEMERAL_KEYS", raising=False)

    minted: list[dict] = []

    class _FakeAdminClient:
        def create_key(self, **kwargs):
            minted.append(kwargs)
            return {"id": "gw-local-key", "key": "sk-local-gateway-key"}

    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_acquire_gateway_admin_client",
        lambda _run_id: _FakeAdminClient(),
    )
    assert sandbox_ephemeral_key._ephemeral_keys_enabled() is True

    session = _session(lock)
    sim_env = {
        "AGENTCC_BASE_URL": "https://gateway.example",
        "AGENTCC_API_KEY": "sk-remote-virtual-key",
        "ALK_CLAUDE_GATEWAY_API_KEY": "sk-remote-virtual-key",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
    }

    assert rl_sessions._bind_rl_ephemeral_gateway_key(session, sim_env) is None
    assert sim_env["AGENTCC_API_KEY"] == "sk-remote-virtual-key"
    assert sim_env["ALK_CLAUDE_GATEWAY_API_KEY"] == "sk-remote-virtual-key"
    assert minted == []
    assert rl_sessions._lookup_rl_gateway_key_id(session.id) is None


def test_ephemeral_platform_key_ingested_logs_enforce_gateway_billing_floor(
    lock, charges, settings, monkeypatch, django_capture_on_commit_callbacks
):
    """End-to-end regression test (B1): logs emitted for a platform-org ephemeral
    RL key ingest under the platform org via log_ingestion, and episode settle
    still enforces the gateway ledger billing floor over under-reported sandbox
    usage (and overrides forged customer funding)."""
    from accounts.models import Organization
    from agentcc.models.request_log import AgentccRequestLog
    from agentcc.services.key_metadata import KEY_BILLING_METADATA
    from agentcc.services.log_ingestion import _group_by_org, ingest_request_logs
    from simulate.services import sandbox_ephemeral_key

    platform_org = Organization.objects.create(name="RL Ephemeral Platform Org")
    settings.RL_METERING_PLATFORM_ORG_ID = str(platform_org.id)

    session = _session(lock)
    assert platform_org.id != session.organization_id

    captured_create: dict = {}

    class _FakeAdminClient:
        def create_key(
            self, *, name, owner, models, metadata, expires_at, key_type=None
        ):
            captured_create.update(
                {
                    "name": name,
                    "owner": owner,
                    "models": models,
                    "metadata": dict(metadata),
                    "expires_at": expires_at,
                }
            )
            return {"id": f"gw-e2e-key-{session.id}", "key": "sk-platform-e2e"}

    monkeypatch.setattr(sandbox_ephemeral_key, "_ephemeral_keys_enabled", lambda: True)
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_acquire_gateway_admin_client",
        lambda _run_id: _FakeAdminClient(),
    )

    sim_env = {
        "AGENTCC_BASE_URL": "https://gateway.internal",
        "AGENTCC_API_KEY": "sk-shared-static",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
    }
    key_id = rl_sessions._bind_rl_ephemeral_gateway_key(session, sim_env)
    assert key_id == f"gw-e2e-key-{session.id}"
    meta = captured_create["metadata"]

    gateway_entry = {
        "request_id": f"req-e2e-{session.id}",
        "timestamp": timezone.now().isoformat(),
        "model": "vertex_ai/gemini-3.8-flash",
        "resolved_model": "vertex_ai/gemini-3.8-flash",
        "provider": "vertex_ai",
        "prompt_tokens": 1800,
        "completion_tokens": 950,
        "total_tokens": 2750,
        "status_code": 200,
        "latency_ms": 310,
        "is_stream": False,
        "is_error": False,
        "cache_hit": False,
        "fallback_used": False,
        "guardrail_triggered": False,
        "cost": 0,
        "auth_key_id": key_id,
        "session_id": "spoofed-by-sandbox",
        "metadata": {
            "org_id": meta["org_id"],
            "key_org_id": meta["org_id"],
            f"key_{KEY_BILLING_METADATA}": meta[KEY_BILLING_METADATA],
        },
    }

    # log_ingestion routes the platform-org key's entry to platform_org, not customer org
    groups, unresolved, *_ = _group_by_org([gateway_entry])
    assert unresolved == 0
    assert len(groups) == 1
    assert groups[0][0].id == platform_org.id

    assert ingest_request_logs([gateway_entry]) == 1
    assert (
        AgentccRequestLog.no_workspace_objects.filter(
            organization=platform_org, api_key_id=key_id
        ).count()
        == 1
    )
    assert (
        AgentccRequestLog.no_workspace_objects.filter(
            organization=session.organization, api_key_id=key_id
        ).count()
        == 0
    )

    # Settle must enforce the 2750-token gateway floor over sandbox's forged 5-token claim
    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(5, funding="customer"), graded=False)

    assert len(charges) == 1
    assert charges[0].amount == 2750
    assert charges[0].properties["funding"] == "platform"
    assert charges[0].properties["metering_source"] == "gateway_ledger"


@pytest.mark.parametrize(
    "change_mode",
    ["rotated_to_other_org", "platform_org_none", "platform_org_raises"],
)
def test_ephemeral_platform_key_settle_uses_stored_owning_org_after_platform_org_change(
    change_mode,
    lock,
    charges,
    settings,
    monkeypatch,
    django_capture_on_commit_callbacks,
):
    """When an ephemeral key is minted under platform_org_a and the active platform
    org later rotates or becomes unavailable before episode settle, settle must still
    query the stored owning org (platform_org_a) and enforce the gateway floor."""
    from accounts.models import Organization
    from agentcc.models.request_log import AgentccRequestLog
    from simulate.services import rl_gateway_metering, sandbox_ephemeral_key

    platform_org_a = Organization.objects.create(name="RL Platform Org A")
    platform_org_b = Organization.objects.create(name="RL Platform Org B")
    settings.RL_METERING_PLATFORM_ORG_ID = str(platform_org_a.id)

    session = _session(lock)
    assert len({platform_org_a.id, platform_org_b.id, session.organization_id}) == 3

    class _FakeAdminClient:
        def create_key(
            self, *, name, owner, models, metadata, expires_at, key_type=None
        ):
            return {
                "id": f"gw-stored-org-{change_mode}-{session.id}",
                "key": "sk-platform-stored-org",
            }

    monkeypatch.setattr(sandbox_ephemeral_key, "_ephemeral_keys_enabled", lambda: True)
    monkeypatch.setattr(
        sandbox_ephemeral_key,
        "_acquire_gateway_admin_client",
        lambda _run_id: _FakeAdminClient(),
    )

    sim_env = {
        "AGENTCC_BASE_URL": "https://gateway.internal",
        "AGENTCC_API_KEY": "sk-shared-static",
        "SIMULATOR_LLM_MODEL": "vertex_ai/gemini-3.8-flash",
    }
    key_id = rl_sessions._bind_rl_ephemeral_gateway_key(session, sim_env)
    assert key_id == f"gw-stored-org-{change_mode}-{session.id}"

    # Clear process-local map so settle must recover (key_id, key_org_id) from cache too
    rl_sessions._RL_GATEWAY_KEY_IDS.clear()

    AgentccRequestLog.no_workspace_objects.create(
        organization=platform_org_a,
        request_id=f"req-stored-org-{change_mode}-{session.id}",
        api_key_id=key_id,
        session_id="spoofed-by-sandbox",
        model="vertex_ai/gemini-3.8-flash",
        total_tokens=3100,
    )

    # Now mutate or break the live platform_org() resolution before settle
    if change_mode == "rotated_to_other_org":
        settings.RL_METERING_PLATFORM_ORG_ID = str(platform_org_b.id)
    elif change_mode == "platform_org_none":
        monkeypatch.setattr(rl_gateway_metering, "platform_org", lambda: None)
    else:

        def _boom():
            raise RuntimeError("platform org lookup failed")

        monkeypatch.setattr(rl_gateway_metering, "platform_org", _boom)

    with django_capture_on_commit_callbacks(execute=True):
        _finished(session, _record(5, funding="customer"), graded=False)

    assert len(charges) == 1
    assert charges[0].amount == 3100
    assert charges[0].properties["funding"] == "platform"
    assert charges[0].properties["metering_source"] == "gateway_ledger"


def test_rl_gateway_key_cache_keeps_plain_string_key_id_and_separate_org_key(lock):
    """Rolling-deploy compatibility: the existing Redis cache key must remain a
    plain string key_id so older pods still read it, while the owning org id is
    stored under a companion :org cache key and both are deleted on forget."""
    import uuid

    from django.core.cache import cache

    session = _session(lock)
    org_id = str(uuid.uuid4())
    key_id = f"gw-compat-{session.id}"

    rl_sessions._remember_rl_gateway_key_id(session.id, key_id, organization_id=org_id)

    raw_key = cache.get(f"{rl_sessions._RL_GATEWAY_KEY_CACHE_PREFIX}{session.id}")
    raw_org = cache.get(f"{rl_sessions._RL_GATEWAY_KEY_CACHE_PREFIX}{session.id}:org")
    assert isinstance(raw_key, str)
    assert raw_key == key_id
    assert isinstance(raw_org, str)
    assert raw_org == org_id

    rl_sessions._RL_GATEWAY_KEY_IDS.clear()
    assert rl_sessions._lookup_rl_gateway_key(session.id) == (key_id, org_id)
    assert rl_sessions._lookup_rl_gateway_key_id(session.id) == key_id

    rl_sessions._forget_rl_gateway_key_id(session.id)
    assert cache.get(f"{rl_sessions._RL_GATEWAY_KEY_CACHE_PREFIX}{session.id}") is None
    assert (
        cache.get(f"{rl_sessions._RL_GATEWAY_KEY_CACHE_PREFIX}{session.id}:org") is None
    )
    assert rl_sessions._lookup_rl_gateway_key(session.id) == (None, None)


@pytest.mark.parametrize(
    "case_name",
    ["platform_fault", "ungraded_timeout", "release_removed"],
)
def test_delete_sandbox_sweep_does_not_charge_test_evaluation_trial_sessions(
    case_name, lock, charges, monkeypatch, django_capture_on_commit_callbacks
):
    """B1: RL test trial attempts closed on _PlatformFault, _Ungraded, or
    release_removed carry test_evaluation_id and must NEVER be charged by
    _delete_sandbox sweep."""
    from simulate.models.rl_evaluation import RlEvaluation

    session = _session(lock)
    evaluation = RlEvaluation.no_workspace_objects.create(
        organization=session.organization,
        workspace=session.workspace,
        mode=RlEvaluation.Mode.POLICY_ONLY,
        checkpoint_id=f"ckpt-{case_name}",
        env_name="test-env",
        locked_version=session.locked_version,
        target_key=f"lock:{session.locked_version_id}",
        policy_base_url="https://policy.example.test/v1",
        policy_model="test-policy-model",
        trials=1,
        test_tasks=1,
    )
    RlSession.no_workspace_objects.filter(id=session.id).update(
        test_evaluation=evaluation,
        state=RlSession.State.CLOSED,
        provider_ref=f"sbx-ref-{case_name}",
        moves=[{"tool": "say", "ok": True}],
        grading={"customer_spoke": True},
    )

    class _FakeProvider:
        def get(self, ref, request_timeout=15):
            return ref

        def delete(self, handle, timeout=120, wait=True):
            return True

    monkeypatch.setattr(
        rl_sessions.hosted_sandbox,
        "get_sandbox_provider",
        lambda: _FakeProvider(),
    )

    with django_capture_on_commit_callbacks(execute=True):
        deleted = rl_sessions._delete_sandbox(session.id, fetch_log=False)

    assert deleted is True
    assert charges == []

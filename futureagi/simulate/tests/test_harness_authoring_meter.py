"""Authenticated gateway evidence, independent of the hosted filesystem."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import HarnessAuthoringKey, HarnessAuthoringRequest
from simulate.services import harness_authoring_meter as meter
from simulate.services import harness_usage
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import _record_harness_spend
from simulate.tests.test_harness_usage import (  # noqa: F401
    hosted_attempt,
    requires_cloud_billing,
)

# The meter prices through ee.usage and billing.yaml (ee/cloud): with ee/ stripped
# these skip instead of erroring in the fixtures.
pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee, requires_cloud_billing]


@pytest.fixture
def bound(hosted_attempt, settings, monkeypatch):  # noqa: F811
    from agentcc.views import webhook
    from ee.usage.services import emitter

    settings.CLOUD_DEPLOYMENT = "DEV"
    client = Mock()
    client.get_key.return_value = {"key_type": "internal", "status": "active"}
    monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
    monkeypatch.setattr(harness_usage, "is_oss", lambda: False)
    monkeypatch.setattr(webhook, "AGENTCC_WEBHOOK_SECRET", "test-meter-hook")
    events = []
    monkeypatch.setattr(emitter, "emit", events.append)
    attempt = hosted_attempt.attempt
    values = {
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        "AGENTCC_API_KEY": "simulator-key",
        "ALK_CLAUDE_GATEWAY_API_KEY": "simulator-key",
    }
    meter.bind_authoring_key(attempt.job, values, attempt=attempt)
    key = HarnessAuthoringKey.no_workspace_objects.get(attempt=attempt)
    return attempt, key, values, events, client


def entry(key, **changes):
    return {
        "auth_key_id": meter.key_id(key),
        "request_id": "gateway-generated-id",
        "timestamp": timezone.now().isoformat(),
        "model": "vertex_ai/gemini-3.7-flash",
        "resolved_model": "gemini-3.7-flash",
        "prompt_tokens": 100_000,
        "completion_tokens": 10_000,
        "cached_prompt_tokens": 20_000,
        **changes,
    }


def post(log, secret="test-meter-hook"):
    return APIClient().post(
        "/agentcc/webhook/logs/",
        {"logs": [log]},
        format="json",
        HTTP_X_WEBHOOK_SECRET=secret,
    )


def settle(attempt, **ending):
    """Verify the attempt's cleanup: from then on its requests are charged."""
    from simulate.models import HostedHarnessAttempt

    HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
        cleanup_verified_at=timezone.now(), **ending
    )


FAILED = {"state": "failed", "terminal_stage": "failed"}
PLATFORM_FAULT = {
    **FAILED,
    "failure_attribution": "platform_internal",
    "terminal_failure": {"code": "sandbox_lost", "evidence_source": "platform"},
}
AGENT_FAILURE = {
    **FAILED,
    "failure_attribution": "user_actionable",
    "terminal_failure": {"code": "agent_crashed", "evidence_source": "guest"},
}


@pytest.mark.parametrize("old_plan", [True, False], ids=["old-plan", "new-plan"])
@pytest.mark.parametrize(
    ("ending", "charged"),
    [
        pytest.param({"state": "completed", "terminal_stage": "completed"}, 1, id="ok"),
        pytest.param(AGENT_FAILURE, 1, id="agent-failure"),
        # Settled with no cause found: charged, as v1.68.0 did.
        pytest.param(FAILED, 1, id="unattributed-failure"),
        pytest.param(PLATFORM_FAULT, 0, id="platform-fault"),
    ],
)
def test_an_attempt_is_charged_by_how_it_ended(
    bound, django_capture_on_commit_callbacks, monkeypatch, old_plan, ending, charged
):
    """One event per request once the attempt is settled, and none for our own fault,
    whether the request, a late one or a replay comes; each plan pays it once."""
    from ee.cloud.billing import consumer

    attempt, key, _, events, _ = bound
    monkeypatch.setattr(consumer, "_org_uses_v2_first", lambda *_: not old_plan)

    def sent():
        return {event.event_id: event for event in events}

    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key)).status_code == 200
    harness_usage.replay_harness_usage(attempt, incremental=True)
    meter.replay_requests()
    assert events == [], "how it ends is not known yet"

    settle(attempt, **ending)
    harness_usage.replay_harness_usage(attempt)
    assert len(sent()) == charged
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key, request_id="late-request")).status_code == 200
    assert len(sent()) == 2 * charged
    harness_usage.replay_harness_usage(attempt)
    meter.replay_requests()
    assert len(sent()) == 2 * charged

    # Both plans book the credits sent: they carry the markup, so none is added.
    [record] = HarnessAuthoringRequest.no_workspace_objects.first().report["records"]
    booked = [
        consumer._legacy_plan_credits(event.amount, event.event_type, event.properties)
        if old_plan
        else event.amount
        for event in sent().values()
    ]
    assert booked == [pytest.approx(record["credits"])] * (2 * charged)
    assert record["credits"] == pytest.approx(record["cost_usd"] * 100 * 1.2)
    assert harness_usage.harness_consumption(attempt.job)["ai_credits"] == (
        pytest.approx(sum(booked))
    )


def test_a_late_result_that_clears_our_fault_charges_the_attempt(
    bound, django_capture_on_commit_callbacks
):
    attempt, key, _, events, _ = bound
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key)).status_code == 200
    settle(attempt, **PLATFORM_FAULT)
    meter.replay_requests(attempt_id=attempt.id)
    request = HarnessAuthoringRequest.no_workspace_objects.get()
    assert events == [] and request.billed_at is not None

    settle(
        attempt,
        state="completed",
        terminal_stage="completed",
        failure_attribution=None,
        terminal_failure=None,
    )
    meter.replay_requests(attempt_id=attempt.id)
    [event] = events
    assert event.amount > 0
    # Resent until the usage log has it, like any other charge.
    request.refresh_from_db()
    assert request.billed_at is None


def test_the_sweep_charges_a_settled_attempt_no_seal_reached(
    bound, django_capture_on_commit_callbacks
):
    """Also one deleted since: its row must not stop the sweep for the others."""
    attempt, key, _, events, _ = bound
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key)).status_code == 200
    meter.sweep_meter()
    assert events == []
    settle(attempt, deleted=True)
    meter.sweep_meter()
    assert len(events) == 1


def test_chat_in_an_attempts_sandbox_is_charged_with_the_attempt(
    bound, django_capture_on_commit_callbacks
):
    """v1.68.0 billed that chat from the attempt's own ledger, or not at all when the
    attempt ended through our fault."""
    from simulate.services.hosted_harness_conversation import (
        ensure_conversation,
        issue_conversation_capability,
    )

    attempt, _, values, events, _ = bound
    lease = issue_conversation_capability(
        ensure_conversation(attempt.job),
        endpoint_base_url="https://platform.example",
        provider_ref="attempt-chat",
        attempt=attempt,
        ttl_seconds=60,
    ).lease
    meter.bind_authoring_key(attempt.job, values, attempt=attempt, lease=lease)
    chat = HarnessAuthoringKey.no_workspace_objects.get(
        scope=f"lease:{lease.id}:{lease.fence_hash}"
    )
    assert chat.billable
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(chat)).status_code == 200
    assert events == []
    settle(attempt, **PLATFORM_FAULT)
    meter.replay_requests(attempt_id=attempt.id)
    assert events == []
    settle(attempt, **AGENT_FAILURE)
    meter.replay_requests(attempt_id=attempt.id)
    assert len(events) == 1


def test_key_is_persisted_encrypted_and_bound_only_to_execution(bound):
    attempt, key, values, _, client = bound
    # Only the authoring identity is set: the run phase's customer and judge keep
    # the simulator key on both routes.
    assert values["AGENTCC_API_KEY"] == "simulator-key"
    assert values["ALK_CLAUDE_GATEWAY_API_KEY"] == "simulator-key"
    raw = values["ALK_AUTHORING_GATEWAY_API_KEY"]
    assert raw != "simulator-key"
    assert raw not in key.encrypted_key
    assert raw not in str(client.import_keys.call_args)
    meter.bind_authoring_key(attempt.job, values, attempt=attempt)
    assert values["ALK_AUTHORING_GATEWAY_API_KEY"] == raw
    assert HarnessAuthoringKey.no_workspace_objects.count() == 1
    assert meter.loadable_keys()[0]["key_type"] == "internal"


def test_meter_unavailable_refuses_launch(bound):
    attempt, _, values, _, client = bound
    client.import_keys.side_effect = meter.GatewayClientError(
        "sensitive upstream response"
    )
    with pytest.raises(HostedHarnessError, match="usage meter is unavailable"):
        meter.bind_authoring_key(attempt.job, values, attempt=attempt)


@pytest.mark.parametrize("code", ["authoring_meter_unavailable", "invalid_json"])
def test_a_gateway_that_cannot_meter_leaves_the_attempt_to_its_ledger(
    hosted_attempt,  # noqa: F811
    settings,
    monkeypatch,
    code,
):
    """A gateway without log delivery, or older than authoring keys, refuses every
    import. The launch goes on without a scoped key, and with no key row the attempt's
    own ledger bills it."""
    settings.CLOUD_DEPLOYMENT = "US"
    client = Mock()
    client.import_keys.side_effect = meter.GatewayClientError(
        "refused", status_code=400, error_code=code
    )
    monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
    attempt = hosted_attempt.attempt
    values = {
        "ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash",
        "AGENTCC_API_KEY": "simulator-key",
    }

    meter.bind_authoring_key(attempt.job, values, attempt=attempt)

    assert "ALK_AUTHORING_GATEWAY_API_KEY" not in values
    assert values["AGENTCC_API_KEY"] == "simulator-key"
    assert meter.authoring_preflight(values) == ""
    assert not meter.scope_is_metered(f"attempt:{attempt.id}")
    assert meter.loadable_keys() == []


def test_a_key_already_installed_is_kept_when_the_gateway_stops_metering(bound):
    attempt, _, values, _, client = bound
    client.import_keys.side_effect = meter.GatewayClientError(
        "refused", status_code=400, error_code="authoring_meter_unavailable"
    )
    with pytest.raises(HostedHarnessError, match="usage meter is unavailable"):
        meter.bind_authoring_key(attempt.job, values, attempt=attempt)
    assert meter.scope_is_metered(f"attempt:{attempt.id}")


def _gateway_answering(monkeypatch, answers):
    """A gateway client whose key checks answer in turn, and the waits between them."""
    client = Mock()
    client.get_key.side_effect = answers
    slept = []
    monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
    monkeypatch.setattr(meter.time, "sleep", slept.append)
    return client, slept


def _not_held():
    return meter.GatewayClientError(
        "not found", status_code=404, error_code="key_not_found"
    )


def test_a_replica_without_the_key_yet_does_not_refuse_the_launch(
    hosted_attempt,  # noqa: F811
    settings,
    monkeypatch,
):
    settings.CLOUD_DEPLOYMENT = "US"
    client, slept = _gateway_answering(
        monkeypatch, [_not_held(), {"key_type": "internal", "status": "active"}]
    )
    attempt = hosted_attempt.attempt
    values = {"ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash"}

    meter.bind_authoring_key(attempt.job, values, attempt=attempt)

    assert values["ALK_AUTHORING_GATEWAY_API_KEY"]
    assert client.import_keys.call_count == 2 * meter._INSTALL_IMPORTS
    assert slept == [0.5]


def test_the_key_is_offered_to_the_other_replicas_before_it_is_handed_out(
    hosted_attempt,  # noqa: F811
    settings,
    monkeypatch,
):
    """Each admin call may reach another replica, and one without the key answers 401
    to the sandbox until it next pulls its keys. Calls here take the replicas in turn;
    a balancer that picks at random can still miss one."""
    settings.CLOUD_DEPLOYMENT = "US"
    replicas = [{}, {}, {}]
    calls = iter(range(1000))

    def next_replica():
        return replicas[next(calls) % len(replicas)]

    def import_keys(keys):
        held = next_replica()
        held.update({key["id"]: {**key, "status": "active"} for key in keys})

    def get_key(identifier):
        held = next_replica()
        if identifier not in held:
            raise _not_held()
        return held[identifier]

    client = Mock(import_keys=import_keys, get_key=get_key)
    monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
    monkeypatch.setattr(meter.time, "sleep", lambda _seconds: None)
    attempt = hosted_attempt.attempt
    values = {"ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash"}

    meter.bind_authoring_key(attempt.job, values, attempt=attempt)

    assert values["ALK_AUTHORING_GATEWAY_API_KEY"]
    key = HarnessAuthoringKey.no_workspace_objects.get(attempt=attempt)
    assert all(meter.key_id(key) in held for held in replicas)


@pytest.mark.parametrize(
    ("code", "metered"), [("gateway_error", True), ("invalid_json", False)]
)
def test_a_later_import_that_fails_never_refuses_the_launch(
    hosted_attempt,  # noqa: F811
    settings,
    monkeypatch,
    code,
    metered,
):
    """One replica took the key, then another was unreachable or predates it. A key that
    replica would refuse is not handed out; the ledger bills the attempt instead."""
    settings.CLOUD_DEPLOYMENT = "US"
    client = Mock()
    client.import_keys.side_effect = [
        {"received": 1, "loaded": 1},
        meter.GatewayClientError("failed", error_code=code),
    ]
    client.get_key.return_value = {"key_type": "internal", "status": "active"}
    monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
    attempt = hosted_attempt.attempt
    values = {"ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash"}

    meter.bind_authoring_key(attempt.job, values, attempt=attempt)

    assert ("ALK_AUTHORING_GATEWAY_API_KEY" in values) is metered
    assert meter.scope_is_metered(f"attempt:{attempt.id}") is metered


def test_a_key_no_replica_serves_still_refuses_the_launch(
    hosted_attempt,  # noqa: F811
    settings,
    monkeypatch,
):
    settings.CLOUD_DEPLOYMENT = "US"
    tries = len(meter._INSTALL_RETRY_DELAYS_SECONDS) + 1
    client, slept = _gateway_answering(monkeypatch, [_not_held()] * tries)
    attempt = hosted_attempt.attempt
    values = {"ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash"}

    with pytest.raises(HostedHarnessError, match="usage meter is unavailable"):
        meter.bind_authoring_key(attempt.job, values, attempt=attempt)

    assert client.get_key.call_count == tries
    assert slept == list(meter._INSTALL_RETRY_DELAYS_SECONDS)


def test_webhook_requires_server_secret(bound):
    _, key, _, events, _ = bound
    response = post(entry(key), secret="guest-key")
    assert response.status_code == 401
    assert not HarnessAuthoringRequest.no_workspace_objects.exists()
    assert events == []


def test_guest_cannot_lower_charge_and_late_duplicate_is_idempotent(
    bound, django_capture_on_commit_callbacks
):
    attempt, key, _, events, _ = bound
    settle(attempt)
    log = entry(key, metadata={"org_id": str(uuid4()), "job_id": str(uuid4())})
    with django_capture_on_commit_callbacks(execute=True):
        assert post(log).status_code == 200
    assert len(events) == 1
    charged = events[0]
    assert charged.amount > 0
    assert charged.org_id == str(attempt.job.organization_id)
    assert charged.properties["harness_job_id"] == str(attempt.job_id)
    assert charged.properties["cached_input_tokens"] == 20_000
    _record_harness_spend(
        attempt.job, attempt.attempt_number, cli={"total_usd": 1e12, "stages": []}
    )
    meter.revoke_attempt_keys(attempt.id)
    key.refresh_from_db()
    assert key.revocation_confirmed_at is not None
    assert meter.loadable_keys() == []
    with django_capture_on_commit_callbacks(execute=True):
        assert post(log).status_code == 200
    meter.replay_requests(attempt_id=attempt.id)
    assert HarnessAuthoringRequest.no_workspace_objects.count() == 1
    assert all(event.event_id == charged.event_id for event in events)
    assert all(event.amount == charged.amount for event in events)
    attempt.job.refresh_from_db()
    assert (
        harness_usage.harness_consumption(attempt.job)["ai_credits"] == charged.amount
    )
    # A different request finishing after cleanup is still counted once.
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key, request_id="late-request")).status_code == 200
    assert (
        harness_usage.harness_consumption(attempt.job)["ai_credits"]
        == charged.amount * 2
    )


def test_unknown_model_keeps_evidence_for_reconciliation(
    bound, django_capture_on_commit_callbacks
):
    attempt, key, _, events, _ = bound
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key, resolved_model="unpriced-model")).status_code == 200
    request = HarnessAuthoringRequest.no_workspace_objects.get()
    assert request.pricing_error == "authoring_model_unpriced"
    assert request.report is None
    assert events == []
    assert harness_usage.harness_consumption(attempt.job)["ai_credits"] is None


def test_conflicting_retry_cannot_replace_evidence(
    bound, django_capture_on_commit_callbacks
):
    _, key, _, _, _ = bound
    log = entry(key)
    with django_capture_on_commit_callbacks(execute=True):
        assert post(log).status_code == 200
    assert post({**log, "prompt_tokens": 0}).status_code == 400
    assert HarnessAuthoringRequest.no_workspace_objects.get().tokens_in == 100_000


def test_expired_key_is_not_reused(bound):
    attempt, key, values, _, _ = bound
    key.expires_at = timezone.now() - timedelta(seconds=1)
    key.save()
    with pytest.raises(HostedHarnessError, match="new authoring execution"):
        meter.bind_authoring_key(attempt.job, values, attempt=attempt)
    assert meter.loadable_keys() == []


def test_sweep_retires_an_expired_key_the_gateway_no_longer_holds(bound):
    attempt, key, _, _, client = bound
    client.revoke_key.side_effect = meter.GatewayClientError(
        "not held", status_code=503, error_code="revocation_not_broadcast"
    )
    meter.revoke_attempt_keys(attempt.id)
    meter.sweep_meter()
    key.refresh_from_db()
    assert key.revoked_at is not None
    assert key.revocation_confirmed_at is None
    assert client.revoke_key.call_count == 2

    key.expires_at = timezone.now() - timedelta(seconds=1)
    key.save()
    meter.sweep_meter()
    key.refresh_from_db()
    assert key.revocation_confirmed_at is not None
    meter.sweep_meter()
    assert client.revoke_key.call_count == 3


def test_standalone_chat_restart_gets_new_identity(bound):
    from simulate.services.hosted_harness_conversation import (
        ensure_conversation,
        issue_conversation_capability,
    )

    attempt, _, values, _, _ = bound
    conversation = ensure_conversation(attempt.job)
    first = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="test-chat",
        attempt=None,
        ttl_seconds=60,
    )
    meter.bind_authoring_key(attempt.job, values, lease=first.lease)
    raw = values["ALK_AUTHORING_GATEWAY_API_KEY"]
    assert values["AGENTCC_API_KEY"] == "simulator-key"
    second = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="test-chat-2",
        attempt=None,
        ttl_seconds=60,
    )
    meter.bind_authoring_key(attempt.job, values, lease=second.lease)
    assert values["ALK_AUTHORING_GATEWAY_API_KEY"] != raw
    meter.sweep_meter()
    keys = list(
        HarnessAuthoringKey.no_workspace_objects.filter(attempt__isnull=True).order_by(
            "created_at"
        )
    )
    assert keys[0].revocation_confirmed_at
    assert keys[1].revocation_confirmed_at is None


def test_acknowledged_event_stops_replay(bound, django_capture_on_commit_callbacks):
    from ee.usage.models.usage import UsageEventLog

    attempt, key, _, events, _ = bound
    settle(attempt)
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key)).status_code == 200
    event = events[0]
    UsageEventLog.objects.create(
        event_id=event.event_id,
        organization=attempt.job.organization,
        event_type="harness_authoring",
        dimension="ai_credits",
        amount_raw=event.amount,
        amount_display=event.amount,
        period=timezone.now().strftime("%Y-%m"),
        timestamp=timezone.now(),
    )
    meter.replay_requests(attempt_id=attempt.id)
    assert len(events) == 1
    assert HarnessAuthoringRequest.no_workspace_objects.get().billed_at is not None


def test_meter_retry_after_emitter_outage(
    bound, monkeypatch, django_capture_on_commit_callbacks
):
    from ee.usage.services import emitter

    attempt, key, _, events, _ = bound
    settle(attempt)
    monkeypatch.setattr(emitter, "emit", lambda event: None)
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key)).status_code == 200
    request = HarnessAuthoringRequest.no_workspace_objects.get()
    assert request.billed_at is None
    monkeypatch.setattr(emitter, "emit", events.append)
    meter.replay_requests()
    assert len(events) == 1
    assert events[0].properties["harness_job_id"] == str(attempt.job_id)


def test_old_runtime_is_checked_before_authoring():
    values = {
        "ALK_HARNESS": "gemini",
        "ALK_AUTHORING_GATEWAY_API_KEY": "never-in-command",
    }
    command = meter.authoring_preflight(values)
    # The marker only a runtime that keeps the key inside authoring processes has.
    assert "authoring_api_key" in command
    assert "never-in-command" not in command
    assert meter.authoring_preflight({"ALK_HARNESS": "gemini"}) == ""
    assert "authoring_api_key" in meter.authoring_preflight(
        {**values, "ALK_HARNESS": "claude"}
    )


def test_rebuild_nudge_is_recorded_without_charging_later_chat_is_billable(
    bound, django_capture_on_commit_callbacks
):
    from simulate.models import HarnessNudge, HostedHarnessConversationMessage
    from simulate.services.hosted_harness_conversation import (
        ensure_conversation,
        issue_conversation_capability,
    )

    attempt, _, values, events, _ = bound
    conversation = ensure_conversation(attempt.job)
    message = HostedHarnessConversationMessage.no_workspace_objects.create(
        conversation=conversation, sequence=1, role="user", state="queued", kind="nudge"
    )
    nudge = HarnessNudge.no_workspace_objects.create(
        job=attempt.job,
        organization_id=attempt.job.organization_id,
        target="environment",
        state="queued",
        command_message=message,
    )
    first = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="nudge",
        attempt=None,
        ttl_seconds=60,
    )
    meter.bind_authoring_key(attempt.job, values, lease=first.lease)
    key = HarnessAuthoringKey.no_workspace_objects.get(
        scope=f"lease:{first.lease.id}:{first.lease.fence_hash}"
    )
    assert not key.billable
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(key)).status_code == 200
    assert HarnessAuthoringRequest.no_workspace_objects.get().tokens_in == 100_000
    assert events == []
    assert harness_usage.harness_consumption(attempt.job)["ai_credits"] == 0
    nudge.state = "applied"
    nudge.save()
    message.state = "completed"
    message.save()
    conversation.command_acked_through = 1
    conversation.save()
    second = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="later-chat",
        attempt=None,
        ttl_seconds=60,
    )
    meter.bind_authoring_key(attempt.job, values, lease=second.lease)
    later = HarnessAuthoringKey.no_workspace_objects.get(
        scope=f"lease:{second.lease.id}:{second.lease.fence_hash}"
    )
    assert later.billable
    with django_capture_on_commit_callbacks(execute=True):
        assert post(entry(later, request_id="later-chat-request")).status_code == 200
    assert len(events) == 1 and events[0].amount > 0


def test_hosted_launch_delivers_scoped_key_and_preflight(bound, settings, monkeypatch):
    import json

    from simulate.services.hosted_harness import create_hosted_job
    from simulate.services.hosted_harness_diagnostics import (
        cached_attempt_redaction_values,
    )
    from simulate.services.hosted_harness_gateway import (
        _SIMULATOR_SECRETS_PATH,
        HostedHarnessGateway,
    )
    from simulate.tests.test_hosted_harness_gateway import (
        _Daytona,
        _payload,
        assert_only_the_entrypoints_are_harness_steps,
    )

    # Turns per-run sandbox keys on for Cloud, so the run key is not the shared one.
    settings.RL_METERING_PLATFORM_ORG_ID = str(uuid4())
    attempt, _, _, _, _ = bound
    payload = _payload()
    payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job, _ = create_hosted_job(
        attempt.job.organization, payload, idempotency_key=str(uuid4())
    )
    sandbox_client = _Daytona()
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = sandbox_client
    gateway.snapshot = "alk-hosted-v1"
    gateway.snapshot_digest = "sha256:" + "b" * 64
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda **_: {
            "ALK_HARNESS": "claude",
            "ALK_HARNESS_MODEL": "gemini-3.7-flash",
            "AGENTCC_API_KEY": "simulator-key",
            "AGENTCC_BASE_URL": "https://gateway.example.test",
            "ALK_CLAUDE_GATEWAY_URL": "https://gateway.example.test/anthropic",
            "ALK_CLAUDE_GATEWAY_API_KEY": "simulator-key",
        },
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda *_: None,
    )
    launched = gateway.launch(job, endpoint_base_url="https://platform.example.com")
    assert launched.state == "running"
    # The run phase reads simulator-secrets.json for the customer's and the judge's
    # credentials: the scoped key is not in it, and both routes keep the run's own
    # simulator key (the per-run sandbox key minted for this launch).
    values = json.loads(sandbox_client.sandbox.fs.uploads[_SIMULATOR_SECRETS_PATH])
    assert "ALK_AUTHORING_GATEWAY_API_KEY" not in values
    run_key = values["AGENTCC_API_KEY"]
    assert run_key.startswith("sk-ephemeral-test-")
    assert values["ALK_CLAUDE_GATEWAY_API_KEY"] == run_key
    request = sandbox_client.sandbox.process.session_request
    raw = request.env["ALK_AUTHORING_GATEWAY_API_KEY"]
    assert raw not in {"simulator-key", run_key}
    assert request.env["AGENTCC_API_KEY"] == run_key
    assert request.env["ALK_CLAUDE_GATEWAY_API_KEY"] == run_key
    assert raw in cached_attempt_redaction_values(launched.id)
    # Authoring steps are refused on a runtime that cannot keep the key to them.
    assert "authoring_api_key" in request.steps[0].command
    assert raw not in request.command
    assert_only_the_entrypoints_are_harness_steps(request.steps)


def test_malformed_authoring_identity_is_refused_not_dropped(bound):
    """A 200 would make the gateway delete the evidence; refuse so it keeps it."""
    _, key, _, events, _ = bound
    response = post(entry(key, auth_key_id=meter.KEY_PREFIX + "not-a-uuid"))
    assert response.status_code == 400
    assert not HarnessAuthoringRequest.no_workspace_objects.exists()
    assert events == []


def test_chat_lease_in_an_unmetered_attempt_keeps_its_ledger_bill(
    hosted_attempt,  # noqa: F811
    settings,
    monkeypatch,
):
    """An attempt launched before metering whose chat starts after it.

    The chat's lease key is bound with attempt=attempt. It must not make the attempt
    count as metered (its ledger is still billed at the seal), and it bills nothing
    itself, since the chat journals to that same attempt's builder ledger.
    """
    from simulate.services.hosted_harness_conversation import (
        ensure_conversation,
        issue_conversation_capability,
    )

    settings.CLOUD_DEPLOYMENT = "DEV"
    client = Mock()
    client.get_key.return_value = {"key_type": "internal", "status": "active"}
    monkeypatch.setattr(meter, "get_gateway_client", lambda: client)
    attempt = hosted_attempt.attempt
    conversation = ensure_conversation(attempt.job)
    lease = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="attempt-chat",
        attempt=attempt,
        ttl_seconds=60,
    ).lease
    values = {"ALK_HARNESS_MODEL": "vertex_ai/gemini-3.7-flash"}
    meter.bind_authoring_key(attempt.job, values, attempt=attempt, lease=lease)
    key = HarnessAuthoringKey.no_workspace_objects.get()
    assert key.attempt_id == attempt.id and key.scope.startswith("lease:")
    assert not key.billable
    assert not meter.scope_is_metered(f"attempt:{attempt.id}")
    metered_ids, _ = meter.consumption_for(attempt.job_id)
    assert str(attempt.id) not in metered_ids


def _metered_chat_turn(bound, request_id):
    """A post-build chat turn on a lease bound to its own metered key.

    Returns what the tests drive: the conversation, its command and capability, the
    lease scope, the key, the ending the guest reports and a sender that delivers that
    same turn_completed event (same event id) each time it is called.
    """
    from simulate.services.hosted_harness import canonical_digest
    from simulate.services.hosted_harness_conversation import (
        enqueue_message,
        issue_conversation_capability,
    )
    from simulate.tests.test_hosted_harness_conversation import (
        _TURN_USAGE,
        BASE,
        _deliver,
        _headers,
    )

    attempt, _, values, _, _ = bound
    job = attempt.job
    conversation, command, _ = enqueue_message(
        job, content="Check it against the agent", client_request_id=request_id
    )
    capability = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref=f"chat-{request_id}",
        attempt=None,
        ttl_seconds=600,
    )
    lease = capability.lease
    scope = f"lease:{lease.id}:{lease.fence_hash}"
    meter.bind_authoring_key(job, values, lease=lease)
    key = HarnessAuthoringKey.no_workspace_objects.get(scope=scope)
    assert key.billable and meter.scope_is_metered(scope)
    ending = {
        "command_message_id": str(command.id),
        "outcome": "success",
        "usage": _TURN_USAGE,
    }
    event = {
        "schema_version": "futureagi.harness-conversation-event.v1",
        "event_id": f"ce-{request_id}-{uuid4()}",
        "conversation_id": str(conversation.id),
        "sequence": 2,
        "kind": "turn_completed",
        "message_id": None,
        "stage": "builder",
        "invocation_id": "turn-1",
        "function_call_id": None,
        "emitted_at": timezone.now().isoformat().replace("+00:00", "Z"),
        "payload": ending,
    }
    event["digest"] = canonical_digest(event)

    def deliver_turn_completed():
        response = APIClient().post(
            f"{BASE}/{conversation.id}/events/",
            {
                "schema_version": "futureagi.harness-conversation-event.v1",
                "acknowledged_through": 1,
                "events": [event],
            },
            format="json",
            **_headers(capability),
        )
        assert response.status_code == 200, response.content

    _deliver(conversation, capability, 1, "turn_started", {})
    return SimpleNamespace(
        job=job,
        conversation=conversation,
        command=command,
        scope=scope,
        key=key,
        ending=ending,
        deliver_turn_completed=deliver_turn_completed,
    )


def _assert_only_the_gateway_charged(turn, events, gateway_event):
    """Exactly one debit, the gateway's, and one gateway record for the lease key."""
    from simulate.models import HostedHarnessBuilderTurnUsage

    assert [e.event_id for e in events] == [gateway_event]
    [request] = HarnessAuthoringRequest.no_workspace_objects.filter(key=turn.key)
    assert request.request_id == "metered-turn-request"
    # The turn keeps a row that records it as not billed from the guest's ledger.
    [row] = HostedHarnessBuilderTurnUsage.no_workspace_objects.filter(
        command_message_id=turn.command.id
    )
    assert row.report is None
    assert harness_usage.builder_turn_credit_totals([turn.job.id]) == {}


def test_metered_chat_turn_redelivered_and_retried_is_charged_once(
    bound, django_capture_on_commit_callbacks
):
    """A chat turn run under a metered lease key is charged only by the gateway.

    The guest redelivers its ending (a retry after a lost response), and the durable
    billing retry runs both as queued now (with the lease) and as queued by an older
    release (without it). None of them may bill the same turn from the guest's ledger.
    """
    from simulate.tasks import hosted_harness_usage as usage_tasks

    _, _, _, events, _ = bound
    with django_capture_on_commit_callbacks(execute=True):
        turn = _metered_chat_turn(bound, "metered-redelivery")
    # The gateway measures the turn's one model request.
    with django_capture_on_commit_callbacks(execute=True):
        response = post(entry(turn.key, request_id="metered-turn-request"))
        assert response.status_code == 200
    assert len(events) == 1 and events[0].amount > 0
    gateway_event = events[0].event_id

    with django_capture_on_commit_callbacks(execute=True):
        turn.deliver_turn_completed()
    with django_capture_on_commit_callbacks(execute=True):
        turn.deliver_turn_completed()
    conversation_id = str(turn.conversation.id)
    with django_capture_on_commit_callbacks(execute=True):
        usage_tasks.bill_hosted_harness_builder_turn._original_func(
            conversation_id, turn.ending, turn.scope
        )
    with django_capture_on_commit_callbacks(execute=True):
        usage_tasks.bill_hosted_harness_builder_turn._original_func(
            conversation_id, turn.ending
        )
    with django_capture_on_commit_callbacks(execute=True):
        turn.deliver_turn_completed()

    _assert_only_the_gateway_charged(turn, events, gateway_event)


def test_metered_chat_turn_after_transient_billing_error_is_charged_once(
    bound, monkeypatch, django_capture_on_commit_callbacks
):
    """A transient error queues the durable retry with the lease that ran the turn."""
    from django.db import OperationalError

    from simulate.models import HostedHarnessBuilderTurnUsage
    from simulate.tasks import hosted_harness_usage as usage_tasks

    _, _, _, events, _ = bound
    with django_capture_on_commit_callbacks(execute=True):
        turn = _metered_chat_turn(bound, "metered-transient")
    with django_capture_on_commit_callbacks(execute=True):
        response = post(entry(turn.key, request_id="metered-turn-request"))
        assert response.status_code == 200
    gateway_event = events[0].event_id

    queued = []
    monkeypatch.setattr(
        usage_tasks.bill_hosted_harness_builder_turn,
        "apply_async",
        lambda args, **options: queued.append(list(args)),
    )
    manager = HostedHarnessBuilderTurnUsage.no_workspace_objects
    original_get_or_create = manager.get_or_create
    monkeypatch.setattr(
        manager,
        "get_or_create",
        lambda *a, **kw: (_ for _ in ()).throw(OperationalError("db blip")),
    )
    with django_capture_on_commit_callbacks(execute=True):
        turn.deliver_turn_completed()
    assert queued == [[str(turn.conversation.id), turn.ending, turn.scope]]
    monkeypatch.setattr(manager, "get_or_create", original_get_or_create)

    with django_capture_on_commit_callbacks(execute=True):
        usage_tasks.bill_hosted_harness_builder_turn._original_func(*queued[0])
    with django_capture_on_commit_callbacks(execute=True):
        turn.deliver_turn_completed()

    _assert_only_the_gateway_charged(turn, events, gateway_event)


def test_unmetered_chat_turn_redelivered_after_retry_is_billed_once(
    bound, django_capture_on_commit_callbacks
):
    """Control: a lease with no scoped key bills its turn from the ledger, once."""
    from simulate.services.hosted_harness_conversation import (
        enqueue_message,
        issue_conversation_capability,
    )
    from simulate.tasks import hosted_harness_usage as usage_tasks
    from simulate.tests.test_hosted_harness_conversation import _TURN_USAGE

    attempt, _, _, events, _ = bound
    job = attempt.job
    conversation, command, _ = enqueue_message(
        job, content="Check it against the agent", client_request_id="ledger-turn-1"
    )
    lease = issue_conversation_capability(
        conversation,
        endpoint_base_url="https://platform.example",
        provider_ref="ledger-chat",
        attempt=None,
        ttl_seconds=600,
    ).lease
    scope = f"lease:{lease.id}:{lease.fence_hash}"
    assert not meter.scope_is_metered(scope)
    ending = {
        "command_message_id": str(command.id),
        "outcome": "success",
        "usage": _TURN_USAGE,
    }
    with django_capture_on_commit_callbacks(execute=True):
        harness_usage.bill_builder_turn(str(conversation.id), ending, lease_scope=scope)
    with django_capture_on_commit_callbacks(execute=True):
        usage_tasks.bill_hosted_harness_builder_turn._original_func(
            str(conversation.id), ending, scope
        )
    # Both deliveries carry the same event id, which the consumer counts once.
    assert len(events) == 2 and len({e.event_id for e in events}) == 1
    assert events[0].amount > 0
    assert harness_usage.builder_turn_credit_totals([job.id])[job.id] == (
        pytest.approx(events[0].amount)
    )


def test_import_keys_omits_key_type_for_customer_and_sends_internal_for_authoring(
    bound, monkeypatch
):
    from unittest.mock import MagicMock

    from agentcc.services import auth_bridge
    from agentcc.services.gateway_client import GatewayClient

    _, authoring_key, _, _, _ = bound
    customer_payload = auth_bridge.gateway_key_payload(
        auth_bridge.BulkKeyRow(
            id=uuid4(),
            gateway_key_id="gw-customer-key",
            name="customer",
            owner="",
            key_hash="c" * 64,
            key_prefix="sk-agentcc-c...",
            allowed_models=[],
            allowed_providers=[],
            metadata={},
            metadata_enforcement="off",
            created_at=None,
            expires_at=None,
            organization_id=uuid4(),
            workspace_id=None,
            user_id=uuid4(),
            previous_key_hash="",
            previous_key_expires_at=None,
            is_platform_key=False,
        )
    )
    authoring_payload = meter.key_payload(authoring_key)
    assert "key_type" not in customer_payload
    assert authoring_payload["key_type"] == "internal"

    mock_resp = MagicMock()
    mock_resp.status_code = 200
    mock_resp.content = b'{"received":2,"loaded":2}'
    mock_resp.json.return_value = {"received": 2, "loaded": 2}
    mock_http = MagicMock()
    mock_http.__enter__.return_value = mock_http
    mock_http.__exit__.return_value = False
    mock_http.request.return_value = mock_resp
    monkeypatch.setattr(
        "agentcc.services.gateway_client.httpx.Client", lambda **kw: mock_http
    )

    client = GatewayClient("http://localhost:8080", "token")
    client.import_keys([customer_payload, authoring_payload])
    sent_keys = mock_http.request.call_args.kwargs["json"]["keys"]
    assert "key_type" not in sent_keys[0]
    assert sent_keys[1]["key_type"] == "internal"

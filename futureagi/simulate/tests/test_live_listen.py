"""Tests for LV-B14 Listen Live (Vapi WS passthrough + universal LiveKit viewer JWT + T17)."""

from __future__ import annotations

import json
import logging
import uuid
from datetime import UTC, timedelta
from typing import Any
from unittest.mock import patch

import jwt
import pytest
from django.core.cache import cache
from django.test import override_settings
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.constants.live_view import (
    AlkV14EventType,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenMode,
    LiveListenUnavailableReason,
    LiveStageType,
    LiveTrialState,
    LiveViewEventType,
)
from simulate.models import (
    AgentDefinition,
    AgentVersion,
    CallExecution,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessScenario,
    HostedHarnessSecret,
    ProviderCredentials,
    TestExecution,
)
from simulate.selectors.live_events import list_live_run_events
from simulate.selectors.live_run import build_live_run_snapshot
from simulate.serializers.live_view import (
    AlkCallMonitorPayloadSerializer,
    LiveCallMonitorRedactedPayloadSerializer,
    LiveTrialListenSerializer,
    SharedRunReportResponseSerializer,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.hosted_harness import (
    begin_scenarios,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
    request_cancellation,
)
from simulate.services.hosted_harness_ingestion import (
    _event_payload_error,
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.services.live_listen import (
    LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS,
    resolve_trial_listen,
)
from simulate.services.live_listen_cache import (
    get_listen_monitor,
    get_listen_url,
    get_livekit_monitor,
    listen_url_cache_key,
    livekit_monitor_cache_key,
    store_listen_url,
    store_livekit_monitor,
)
from simulate.services.live_run_realtime import (
    build_live_run_event_item,
    sanitize_live_run_event_payload,
)
from tfc.middleware.workspace_context import workspace_context

pytestmark = pytest.mark.django_db


@pytest.fixture(autouse=True)
def _enable_live_view_flag(settings):
    settings.SIMULATE_LIVE_VIEW_ENABLED = True


_SECRET_VAPI_TOKEN = "vapi_cap_secret_9f8e7d6c5b"
_SECRET_VAPI_URL = (
    f"wss://monitor.vapi.example/calls/call-42/listen?sig={_SECRET_VAPI_TOKEN}"
)
_PLATFORM_LK_URL = "wss://platform-lk.futureagi.example"
_PLATFORM_LK_KEY = "lk_platform_key_sentinel_01"
_PLATFORM_LK_SECRET = "lk_platform_secret_sentinel_0123456789abcdef"
_CUSTOMER_LK_URL = "https://customer-lk.acme.example:7880"
_CUSTOMER_LK_WS_URL = "wss://customer-lk.acme.example:7880"
_CUSTOMER_LK_KEY = "lk_customer_key_sentinel_99"
_CUSTOMER_LK_SECRET = "lk_customer_secret_sentinel_fedcba9876543210"
_SECRET_ROOM_NAME = "harness-room-secret-42"


def _harness_room_name(
    job: HostedHarnessJob,
    *,
    scenario_key: str = "cancel-subscription__t1",
    attempt_number: int | None = None,
    slot: int = 1,
    suffix: str = "secret42",
) -> str:
    resolved_attempt = (
        attempt_number
        if attempt_number is not None
        else (job.current_attempt_number or 1)
    )
    return (
        f"harness-{str(job.id)[:8]}-a{resolved_attempt}-{scenario_key}-s{slot}-{suffix}"
    )


@pytest.fixture(autouse=True)
def _clear_cache_around_test():
    cache.clear()
    yield
    cache.clear()


def _job_payload(
    *,
    connector: str,
    source_kind: str = "remote",
    secret_refs: dict[str, dict[str, Any]] | None = None,
    max_duration_seconds: int = 600,
) -> dict[str, Any]:
    source: dict[str, Any] = {
        "kind": source_kind,
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    if (
        connector in {"vapi", "retell", "livekit", "phone"}
        and source_kind == "provider"
    ):
        source["provider"] = connector
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": source,
        "agent": {
            "connector": connector,
            "config": {},
            "secret_refs": dict(secret_refs or {}),
        },
        "scenario_count": 1,
        "seed": 7,
        "runtime": {
            "isolation": "dedicated_vm",
            "cpu_units": 2,
            "memory_mb": 4096,
            "parallelism": 1,
            "concurrency_weight": 1,
            "max_duration_seconds": max_duration_seconds,
            "network_policy": "live",
        },
        "security": {
            "untrusted_source": True,
            "read_only_source": True,
            "allow_privileged": False,
            "allow_host_runtime_control": False,
            "allowed_egress_domains": ["agent.example.com"],
        },
        "retry": {
            "max_infrastructure_attempts": 2,
            "initial_backoff_seconds": 1,
            "max_backoff_seconds": 15,
            "retryable_domains": ["infrastructure", "connectivity"],
        },
        "artifacts": {
            "level": "full",
            "retention_days": 30,
            "allow_bundle_download": False,
            "max_artifact_bytes": 1024,
        },
        "metadata": {},
    }


def _setup_hosted_voice_or_text_run(
    organization,
    workspace,
    *,
    connector: str,
    source_kind: str = "remote",
    idempotency_key: str,
    scenario_key: str = "cancel-subscription__t1",
    agent_version: AgentVersion | None = None,
    agent_definition: AgentDefinition | None = None,
    secret_refs: dict[str, dict[str, Any]] | None = None,
    max_duration_seconds: int = 600,
) -> tuple[HostedHarnessJob, TestExecution, CallExecution, Any]:
    job, _ = create_hosted_job(
        organization,
        _job_payload(
            connector=connector,
            source_kind=source_kind,
            secret_refs=secret_refs,
            max_duration_seconds=max_duration_seconds,
        ),
        idempotency_key=idempotency_key,
    )
    job.workspace = workspace
    if agent_version is not None:
        job.agent_version = agent_version
    job.save(update_fields=["workspace", "agent_version", "updated_at"])

    capability = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example",
        provider_ref="sandbox-live-listen-1",
    )
    modality = (
        "voice" if connector in {"vapi", "retell", "livekit", "phone"} else "chat"
    )
    provisioned = provision_scenarios(
        capability.attempt,
        {
            "operation": "provision",
            "name": "Listen live suite",
            "modality": modality,
            "personas": [
                {
                    "scenario_key": scenario_key,
                    "name": "Caller 1",
                    "situation": "Needs help",
                    "outcome": "Resolved",
                }
            ],
        },
    )["result"]
    capability.attempt.job.refresh_from_db()
    capability.attempt.refresh_from_db()
    begin_scenarios(
        capability.attempt,
        {
            "operation": "begin",
            "run_test_id": provisioned["run_test_id"],
            "scenario_keys": [scenario_key],
        },
    )
    job.refresh_from_db()
    capability.attempt.refresh_from_db()
    job.state = HostedHarnessJob.State.RUNNING
    job.current_stage = "running"
    job.save(update_fields=["state", "current_stage", "updated_at"])

    execution = TestExecution.no_workspace_objects.get(id=job.test_execution_id)
    if agent_definition is not None:
        execution.agent_definition = agent_definition
        execution.save(update_fields=["agent_definition", "updated_at"])
    run_test = execution.run_test
    run_test.workspace = workspace
    run_test.save(update_fields=["workspace", "updated_at"])

    harness_execution = HostedHarnessExecution.no_workspace_objects.filter(
        job=job, execution_key=scenario_key
    ).first()
    if harness_execution is not None and harness_execution.call_execution_id:
        call = CallExecution.no_workspace_objects.get(
            id=harness_execution.call_execution_id
        )
    else:
        registration = HostedHarnessScenario.no_workspace_objects.get(
            job=job, scenario_key=scenario_key
        )
        call = CallExecution.no_workspace_objects.get(id=registration.call_execution_id)
    call.status = CallExecution.CallStatus.ONGOING
    call.save(update_fields=["status", "updated_at"])
    return job, execution, call, capability


def _build_signed_event(
    capability,
    *,
    sequence: int,
    event_type: str,
    payload: dict[str, Any],
    stage: str = "running",
    event_id: str | None = None,
) -> dict[str, Any]:
    return {
        "event_id": event_id
        or f"evt_{capability.attempt.id.hex[:8]}_{sequence:04d}_{uuid.uuid4().hex[:4]}",
        "job_id": str(capability.attempt.job_id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "sequence": sequence,
        "stage": stage,
        "type": event_type,
        "emitted_at": timezone.now().astimezone(UTC).isoformat().replace("+00:00", "Z"),
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _build_signed_receipt(
    job: HostedHarnessJob,
    capability,
    *,
    scenario_key: str,
) -> dict[str, Any]:
    now_iso = timezone.now().astimezone(UTC).isoformat().replace("+00:00", "Z")
    registration = HostedHarnessScenario.no_workspace_objects.get(
        job=job, scenario_key=scenario_key
    )
    body: dict[str, Any] = {
        "schema_version": "futureagi.harness-result.v1",
        "job_id": str(job.id),
        "attempt_id": str(capability.attempt.id),
        "attempt_number": capability.attempt.attempt_number,
        "scenario_key": scenario_key,
        "scenario_id": str(registration.scenario_id),
        "scenario_attempt": 1,
        "world_index": 0,
        "status": "passed",
        "sub_goals": [],
        "evaluations": [],
        "call": {
            "started_at": now_iso,
            "ended_at": now_iso,
            "duration_ms": 15000,
            "turns": 2,
            "transcript_artifact": None,
            "recording_artifacts": [],
        },
        "failure": None,
    }
    body["digest"] = canonical_digest(body)
    return body


def _platform_livekit_settings() -> dict[str, str]:
    return {
        "LIVEKIT_URL": _PLATFORM_LK_URL,
        "LIVEKIT_API_KEY": _PLATFORM_LK_KEY,
        "LIVEKIT_API_SECRET": _PLATFORM_LK_SECRET,
    }


def _decode_and_assert_subscribe_only_jwt(
    *,
    token: str,
    api_key: str,
    api_secret: str,
    expected_room: str,
    max_ttl_seconds: int,
    now_epoch: float,
) -> dict[str, Any]:
    decoded = jwt.decode(token, api_secret, algorithms=["HS256"])
    assert decoded["iss"] == api_key
    assert isinstance(decoded["sub"], str)
    assert decoded["sub"].startswith("live-viewer-")
    assert len(decoded["sub"]) > len("live-viewer-")

    video = decoded["video"]
    assert video["room"] == expected_room
    assert video["roomJoin"] is True
    assert video["canSubscribe"] is True
    assert video["canPublish"] is False
    assert video["canPublishData"] is False
    assert video["hidden"] is True
    assert video.get("roomAdmin") is None
    assert video.get("roomCreate") is None
    assert video.get("roomList") is None
    assert video.get("roomRecord") is None

    assert decoded["nbf"] <= now_epoch + 5
    assert decoded["exp"] <= now_epoch + max_ttl_seconds + 5
    assert decoded["exp"] > now_epoch
    return decoded


def test_t17_vapi_call_monitor_ingest_resolve_and_lifecycle_clearing(
    organization, workspace, caplog, django_capture_on_commit_callbacks
) -> None:
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key="lvb14-vapi-lifecycle",
    )
    future_expiry = (timezone.now() + timedelta(minutes=4)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    event = _build_signed_event(
        capability,
        sequence=1,
        event_type=AlkV14EventType.CALL_MONITOR.value,
        payload={
            "scenario_key": "cancel-subscription__t1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": _SECRET_VAPI_URL,
            "expires_at": future_expiry,
        },
    )

    with caplog.at_level(logging.DEBUG):
        res = ingest_event_batch(capability.attempt, [event])

    assert res == {"acked_through_sequence": 1, "rejected": []}

    stored = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt, sequence=1
    )
    assert stored.payload == {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.VAPI.value,
        "expires_at": future_expiry,
        "redacted": True,
    }
    assert "listen_url" not in stored.payload
    assert _SECRET_VAPI_TOKEN not in json.dumps(stored.payload)

    with caplog.at_level(logging.DEBUG):
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)

    assert resolved == {
        "available": True,
        "mode": LiveListenMode.VAPI_WS.value,
        "provider": CallMonitorProvider.VAPI.value,
        "url": _SECRET_VAPI_URL,
        "livekit_url": None,
        "livekit_token": None,
        "expires_at": future_expiry,
        "reason": None,
    }
    serializer = LiveTrialListenSerializer(data=resolved)
    assert serializer.is_valid(), serializer.errors
    assert _SECRET_VAPI_TOKEN not in caplog.text

    # Receipt clears cache and flips listen to call_ended.
    receipt = _build_signed_receipt(
        job, capability, scenario_key="cancel-subscription__t1"
    )
    ingest_result_receipt(capability.attempt, receipt, replay_usage=False)
    assert (
        get_listen_url(
            execution_id=execution.id, scenario_key="cancel-subscription__t1"
        )
        is None
    )
    after_receipt = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert after_receipt["available"] is False
    assert after_receipt["url"] is None
    assert after_receipt["reason"] == LiveListenUnavailableReason.CALL_ENDED.value

    # Cancel also clears cache for a fresh run.
    job2, execution2, call2, cap2 = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key="lvb14-vapi-cancel",
    )
    ingest_event_batch(
        cap2.attempt,
        [
            _build_signed_event(
                cap2,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_VAPI_URL,
                    "expires_at": future_expiry,
                },
            )
        ],
    )
    assert (
        resolve_trial_listen(job2, call2, execution2, trial_is_running=True)[
            "available"
        ]
        is True
    )
    with django_capture_on_commit_callbacks(execute=True):
        request_cancellation(job2, "user_canceled")
    job2.refresh_from_db()
    assert (
        get_listen_url(
            execution_id=execution2.id, scenario_key="cancel-subscription__t1"
        )
        is None
    )
    after_cancel = resolve_trial_listen(job2, call2, execution2, trial_is_running=True)
    assert after_cancel["available"] is False
    assert after_cancel["reason"] == LiveListenUnavailableReason.CALL_ENDED.value


@pytest.mark.parametrize(
    "connector",
    [
        LiveAgentConnector.VAPI.value,
    ],
)
def test_universal_livekit_call_monitor_mints_subscribe_only_hidden_jwt_for_platform_voice_providers(
    organization, workspace, caplog, connector: str
) -> None:
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=connector,
        idempotency_key=f"lvb14-lk-{connector}",
    )
    room_name = _harness_room_name(job)
    long_expiry = (timezone.now() + timedelta(seconds=600)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    event = _build_signed_event(
        capability,
        sequence=1,
        event_type=AlkV14EventType.CALL_MONITOR.value,
        payload={
            "scenario_key": "cancel-subscription__t1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": room_name,
            "livekit_url": _PLATFORM_LK_URL,
            "expires_at": long_expiry,
        },
    )

    with (
        override_settings(**_platform_livekit_settings()),
        caplog.at_level(logging.DEBUG),
    ):
        res = ingest_event_batch(capability.attempt, [event])
        assert res == {"acked_through_sequence": 1, "rejected": []}

        # Stored DB row MUST be redacted strictly (no room_name or livekit_url).
        stored = HostedHarnessEvent.no_workspace_objects.get(
            attempt=capability.attempt, sequence=1
        )
        assert stored.payload == {
            "scenario_key": "cancel-subscription__t1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "expires_at": long_expiry,
            "redacted": True,
        }
        assert "room_name" not in stored.payload
        assert "livekit_url" not in stored.payload
        assert "listen_url" not in stored.payload

        before_epoch = timezone.now().timestamp()
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)
        resolved_second = resolve_trial_listen(
            job, call, execution, trial_is_running=True
        )

    assert resolved["available"] is True
    assert resolved["mode"] == LiveListenMode.LIVEKIT.value
    assert resolved["provider"] == CallMonitorProvider.LIVEKIT.value
    assert resolved["url"] is None
    assert resolved["livekit_url"] == _PLATFORM_LK_URL
    assert resolved["livekit_token"] is not None
    assert resolved["expires_at"] is not None
    assert resolved["reason"] is None

    serializer = LiveTrialListenSerializer(data=resolved)
    assert serializer.is_valid(), serializer.errors

    claims_first = _decode_and_assert_subscribe_only_jwt(
        token=resolved["livekit_token"],
        api_key=_PLATFORM_LK_KEY,
        api_secret=_PLATFORM_LK_SECRET,
        expected_room=room_name,
        max_ttl_seconds=LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS,
        now_epoch=before_epoch,
    )
    assert resolved_second["livekit_token"] is not None
    claims_second = _decode_and_assert_subscribe_only_jwt(
        token=resolved_second["livekit_token"],
        api_key=_PLATFORM_LK_KEY,
        api_secret=_PLATFORM_LK_SECRET,
        expected_room=room_name,
        max_ttl_seconds=LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS,
        now_epoch=before_epoch,
    )
    assert claims_first["sub"] != claims_second["sub"]

    # Zero leaks in logs.
    assert _PLATFORM_LK_KEY not in caplog.text
    assert _PLATFORM_LK_SECRET not in caplog.text
    assert resolved["livekit_token"] not in caplog.text
    assert room_name not in caplog.text


def test_livekit_viewer_token_ttl_clamped_to_remaining_monitor_ttl(
    organization, workspace
) -> None:
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key="lvb14-lk-short-ttl",
    )
    room_name = _harness_room_name(job)
    short_expiry = (timezone.now() + timedelta(seconds=75)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    res = ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": room_name,
                    "livekit_url": f"{_PLATFORM_LK_URL}/",
                    "expires_at": short_expiry,
                },
            )
        ],
    )
    assert res == {"acked_through_sequence": 1, "rejected": []}
    cached_lk = get_livekit_monitor(
        execution_id=execution.id, scenario_key="cancel-subscription__t1"
    )
    assert cached_lk is not None
    assert cached_lk["livekit_url"] == _PLATFORM_LK_URL
    with override_settings(**_platform_livekit_settings()):
        before_epoch = timezone.now().timestamp()
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)

    assert resolved["available"] is True
    assert resolved["livekit_token"] is not None
    claims = _decode_and_assert_subscribe_only_jwt(
        token=resolved["livekit_token"],
        api_key=_PLATFORM_LK_KEY,
        api_secret=_PLATFORM_LK_SECRET,
        expected_room=room_name,
        max_ttl_seconds=75,
        now_epoch=before_epoch,
    )
    assert claims["exp"] - claims["nbf"] <= 75


def test_customer_livekit_agent_uses_encrypted_provider_credentials_not_platform(
    user, organization, workspace, caplog
) -> None:
    agent_definition = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Customer LiveKit Agent",
        agent_type=AgentDefinition.AgentTypeChoices.VOICE,
        inbound=True,
        description="Help the caller.",
    )
    agent_version = AgentVersion.objects.create(
        organization=organization,
        agent_definition=agent_definition,
        version_number=1,
        version_name="v1",
        status=AgentVersion.StatusChoices.ACTIVE,
        description="Initial LiveKit version",
        commit_message="Initial LiveKit version",
    )
    ProviderCredentials.objects.create(
        agent_version=agent_version,
        provider_type=ProviderCredentials.ProviderType.LIVEKIT,
        server_url=_CUSTOMER_LK_URL,
        api_key=_CUSTOMER_LK_KEY,
        api_secret=_CUSTOMER_LK_SECRET,
    )

    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.LIVEKIT.value,
        idempotency_key="lvb14-customer-lk-provider-creds",
        agent_version=agent_version,
        agent_definition=agent_definition,
    )
    customer_room = _harness_room_name(job, suffix="cust99")
    future_expiry = (timezone.now() + timedelta(minutes=3)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": customer_room,
                    "livekit_url": _CUSTOMER_LK_WS_URL,
                    "expires_at": future_expiry,
                },
            )
        ],
    )

    with (
        override_settings(**_platform_livekit_settings()),
        caplog.at_level(logging.DEBUG),
    ):
        before_epoch = timezone.now().timestamp()
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)

    assert resolved["available"] is True
    assert resolved["mode"] == LiveListenMode.LIVEKIT.value
    assert resolved["livekit_url"] == _CUSTOMER_LK_WS_URL
    assert resolved["livekit_token"] is not None

    with pytest.raises(jwt.InvalidSignatureError):
        jwt.decode(resolved["livekit_token"], _PLATFORM_LK_SECRET, algorithms=["HS256"])

    _decode_and_assert_subscribe_only_jwt(
        token=resolved["livekit_token"],
        api_key=_CUSTOMER_LK_KEY,
        api_secret=_CUSTOMER_LK_SECRET,
        expected_room=customer_room,
        max_ttl_seconds=180,
        now_epoch=before_epoch,
    )
    assert _CUSTOMER_LK_KEY not in caplog.text
    assert _CUSTOMER_LK_SECRET not in caplog.text
    assert resolved["livekit_token"] not in caplog.text

    # Cross-org isolation: ProviderCredentials belonging to another org MUST NOT be used.
    other_org = Organization.objects.create(name="Other LiveKit Org")
    other_workspace = Workspace.no_workspace_objects.create(
        organization=other_org,
        name="Other LiveKit Workspace",
        created_by=user,
    )
    with workspace_context(other_workspace, organization=other_org):
        job_cross, exec_cross, call_cross, cap_cross = _setup_hosted_voice_or_text_run(
            other_org,
            other_workspace,
            connector=LiveAgentConnector.LIVEKIT.value,
            idempotency_key="lvb14-customer-lk-cross-org",
            agent_version=agent_version,
        )
    ingest_event_batch(
        cap_cross.attempt,
        [
            _build_signed_event(
                cap_cross,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": _harness_room_name(job_cross, suffix="cust99"),
                    "livekit_url": _CUSTOMER_LK_WS_URL,
                    "expires_at": future_expiry,
                },
            )
        ],
    )
    cross_result = resolve_trial_listen(
        job_cross, call_cross, exec_cross, trial_is_running=True
    )
    assert cross_result["available"] is False
    assert cross_result["livekit_token"] is None
    assert cross_result["reason"] == LiveListenUnavailableReason.NOT_READY.value


def test_customer_livekit_agent_resolves_secret_refs_and_fails_closed_when_missing(
    organization, workspace
) -> None:
    HostedHarnessSecret.objects.create(
        organization=organization,
        name="customer_lk_url",
        version="1",
        encrypted_value=_CUSTOMER_LK_WS_URL,
    )
    HostedHarnessSecret.objects.create(
        organization=organization,
        name="customer_lk_key",
        version="1",
        encrypted_value=_CUSTOMER_LK_KEY,
    )
    HostedHarnessSecret.objects.create(
        organization=organization,
        name="customer_lk_secret",
        version="1",
        encrypted_value=_CUSTOMER_LK_SECRET,
    )

    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.LIVEKIT.value,
        idempotency_key="lvb14-customer-lk-secret-refs",
        secret_refs={
            "LIVEKIT_URL": {
                "manager": "platform-vault",
                "purpose": "target_provider",
                "key": "customer_lk_url",
                "version": "1",
            },
            "LIVEKIT_API_KEY": {
                "manager": "platform-vault",
                "purpose": "target_provider",
                "key": "customer_lk_key",
                "version": "1",
            },
            "LIVEKIT_API_SECRET": {
                "manager": "platform-vault",
                "purpose": "target_provider",
                "key": "customer_lk_secret",
                "version": "1",
            },
        },
    )
    vault_room = _harness_room_name(job, suffix="vault1")
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": vault_room,
                    "livekit_url": _CUSTOMER_LK_WS_URL,
                    "expires_at": None,
                },
            )
        ],
    )

    with override_settings(**_platform_livekit_settings()):
        before_epoch = timezone.now().timestamp()
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)

    assert resolved["available"] is True
    assert resolved["livekit_token"] is not None
    _decode_and_assert_subscribe_only_jwt(
        token=resolved["livekit_token"],
        api_key=_CUSTOMER_LK_KEY,
        api_secret=_CUSTOMER_LK_SECRET,
        expected_room=vault_room,
        max_ttl_seconds=LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS,
        now_epoch=before_epoch,
    )

    # Customer LiveKit job with NO customer credentials MUST NOT fall back to platform creds.
    job_missing, exec_missing, call_missing, cap_missing = (
        _setup_hosted_voice_or_text_run(
            organization,
            workspace,
            connector=LiveAgentConnector.LIVEKIT.value,
            idempotency_key="lvb14-customer-lk-missing-creds",
            secret_refs={},
        )
    )
    ingest_event_batch(
        cap_missing.attempt,
        [
            _build_signed_event(
                cap_missing,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": _harness_room_name(job_missing, suffix="nocreds"),
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": None,
                },
            )
        ],
    )
    with override_settings(**_platform_livekit_settings()):
        missing_result = resolve_trial_listen(
            job_missing, call_missing, exec_missing, trial_is_running=True
        )
    assert missing_result["available"] is False
    assert missing_result["livekit_token"] is None
    assert missing_result["reason"] == LiveListenUnavailableReason.NOT_READY.value


def test_vapi_and_livekit_monitors_coexist_prefer_vapi_fallback_to_livekit_and_clear_both(
    organization, workspace
) -> None:
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key="lvb14-vapi-lk-coexist",
    )
    now = timezone.now()
    vapi_expiry = (now + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    livekit_expiry = (now + timedelta(seconds=300)).strftime("%Y-%m-%dT%H:%M:%S.000Z")

    # Send Vapi first, then LiveKit in the SAME batch — LiveKit MUST NOT overwrite Vapi!
    res = ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_VAPI_URL,
                    "expires_at": vapi_expiry,
                },
            ),
            _build_signed_event(
                capability,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": _harness_room_name(job),
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": livekit_expiry,
                },
            ),
        ],
    )
    assert res == {"acked_through_sequence": 2, "rejected": []}
    assert (
        get_listen_monitor(
            execution_id=execution.id, scenario_key="cancel-subscription__t1"
        )
        is not None
    )
    assert (
        get_livekit_monitor(
            execution_id=execution.id, scenario_key="cancel-subscription__t1"
        )
        is not None
    )

    with override_settings(**_platform_livekit_settings()):
        preferred = resolve_trial_listen(
            job, call, execution, trial_is_running=True, now=now + timedelta(seconds=5)
        )
        assert preferred["available"] is True
        assert preferred["mode"] == LiveListenMode.VAPI_WS.value
        assert preferred["url"] == _SECRET_VAPI_URL

        # Once Vapi expires, LiveKit monitor remains intact and serves as universal fallback!
        fallback = resolve_trial_listen(
            job, call, execution, trial_is_running=True, now=now + timedelta(seconds=65)
        )
        assert fallback["available"] is True
        assert fallback["mode"] == LiveListenMode.LIVEKIT.value
        assert fallback["provider"] == CallMonitorProvider.LIVEKIT.value
        assert fallback["url"] is None
        assert fallback["livekit_url"] == _PLATFORM_LK_URL
        assert fallback["livekit_token"] is not None

    # Re-populate Vapi too and verify scenario_grading clears BOTH keys.
    store_listen_url(
        execution_id=execution.id,
        scenario_key="cancel-subscription__t1",
        listen_url=_SECRET_VAPI_URL,
        expires_at=now + timedelta(seconds=200),
    )
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=3,
                event_type=AlkV14EventType.SCENARIO_GRADING.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            )
        ],
    )
    assert (
        cache.get(listen_url_cache_key(execution.id, "cancel-subscription__t1")) is None
    )
    assert (
        cache.get(livekit_monitor_cache_key(execution.id, "cancel-subscription__t1"))
        is None
    )


def test_livekit_origin_mismatch_and_missing_credentials_fail_closed(
    organization, workspace, caplog
) -> None:
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key="lvb14-origin-mismatch",
    )
    room_name = _harness_room_name(job)
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": room_name,
                    "livekit_url": "wss://attacker.evil.example",
                    "expires_at": None,
                },
            )
        ],
    )

    with (
        override_settings(**_platform_livekit_settings()),
        caplog.at_level(logging.DEBUG),
    ):
        mismatch = resolve_trial_listen(job, call, execution, trial_is_running=True)

    assert mismatch["available"] is False
    assert mismatch["livekit_token"] is None
    assert mismatch["reason"] == LiveListenUnavailableReason.NOT_READY.value
    assert "attacker.evil.example" not in caplog.text
    assert _PLATFORM_LK_SECRET not in caplog.text

    # Scheme downgrade (wss configured -> ws reported) also fails closed.
    store_livekit_monitor(
        execution_id=execution.id,
        scenario_key="cancel-subscription__t1",
        room_name=room_name,
        livekit_url="ws://platform-lk.futureagi.example",
    )
    with override_settings(**_platform_livekit_settings()):
        downgrade = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert downgrade["available"] is False
    assert downgrade["reason"] == LiveListenUnavailableReason.NOT_READY.value

    # Missing platform LiveKit credentials fails closed even when origin matches.
    store_livekit_monitor(
        execution_id=execution.id,
        scenario_key="cancel-subscription__t1",
        room_name=room_name,
        livekit_url=_PLATFORM_LK_URL,
    )
    with (
        override_settings(LIVEKIT_URL="", LIVEKIT_API_KEY="", LIVEKIT_API_SECRET=""),
        patch.dict(
            "os.environ",
            {"LIVEKIT_URL": "", "LIVEKIT_API_KEY": "", "LIVEKIT_API_SECRET": ""},
        ),
    ):
        no_creds = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert no_creds["available"] is False
    assert no_creds["livekit_token"] is None
    assert no_creds["reason"] == LiveListenUnavailableReason.NOT_READY.value


@pytest.mark.parametrize(
    ("connector", "source_kind"),
    [
        (LiveAgentConnector.GITHUB.value, "github"),
        (LiveAgentConnector.REMOTE.value, "remote"),
        (LiveAgentConnector.HOSTED_AGENT.value, "github"),
        (LiveAgentConnector.RETELL_CHAT.value, "remote"),
        (LiveAgentConnector.MCP_CLIENT.value, "remote"),
    ],
)
def test_non_voice_connectors_return_not_supported_for_provider(
    organization, workspace, connector: str, source_kind: str
) -> None:
    job, execution, call, _capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=connector,
        source_kind=source_kind,
        idempotency_key=f"lvb14-non-voice-{connector}",
    )
    store_livekit_monitor(
        execution_id=execution.id,
        scenario_key="cancel-subscription__t1",
        room_name=_SECRET_ROOM_NAME,
        livekit_url=_PLATFORM_LK_URL,
    )
    with override_settings(**_platform_livekit_settings()):
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert resolved["available"] is False
    assert resolved["url"] is None
    assert resolved["livekit_token"] is None
    assert (
        resolved["reason"]
        == LiveListenUnavailableReason.NOT_SUPPORTED_FOR_PROVIDER.value
    )


def test_finished_and_not_ready_states_return_expected_reasons(
    organization, workspace
) -> None:
    job, execution, call, _capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key="lvb14-states",
    )

    not_ready = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert not_ready["available"] is False
    assert not_ready["reason"] == LiveListenUnavailableReason.NOT_READY.value

    queued = resolve_trial_listen(
        job,
        call,
        execution,
        trial_is_running=False,
        trial_state=LiveTrialState.QUEUED,
    )
    assert queued["available"] is False
    assert queued["reason"] == LiveListenUnavailableReason.NOT_READY.value

    store_livekit_monitor(
        execution_id=execution.id,
        scenario_key="cancel-subscription__t1",
        room_name=_SECRET_ROOM_NAME,
        livekit_url=_PLATFORM_LK_URL,
    )
    with override_settings(**_platform_livekit_settings()):
        ended = resolve_trial_listen(job, call, execution, trial_is_running=False)
        assert ended["available"] is False
        assert ended["livekit_token"] is None
        assert ended["reason"] == LiveListenUnavailableReason.CALL_ENDED.value

        job.state = HostedHarnessJob.State.COMPLETED
        job.terminal_at = timezone.now()
        job.save(update_fields=["state", "terminal_at", "updated_at"])
        terminal = resolve_trial_listen(job, call, execution, trial_is_running=True)
        assert terminal["available"] is False
        assert terminal["livekit_token"] is None
        assert terminal["reason"] == LiveListenUnavailableReason.CALL_ENDED.value


@pytest.mark.parametrize(
    "invalid_payload",
    [
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "livekit_url": "wss://lk.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "",
            "livekit_url": "wss://lk.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room with space",
            "livekit_url": "wss://lk.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "r" * 256,
            "livekit_url": "wss://lk.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "https://lk.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://user:secret@lk.example.com",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com/rtc",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com//",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com?token=secret",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com#frag",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com:99999",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com:",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com",
            "listen_url": _SECRET_VAPI_URL,
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": _SECRET_VAPI_URL,
            "room_name": "room-1",
            "expires_at": None,
        },
        {
            "scenario_key": "s1",
            "provider": "retell",
            "room_name": "room-1",
            "livekit_url": "wss://lk.example.com",
            "expires_at": None,
        },
    ],
)
def test_call_monitor_livekit_validation_rejects_malformed_payloads_without_leaking_values(
    invalid_payload: dict[str, Any],
) -> None:
    error = _event_payload_error(
        AlkV14EventType.CALL_MONITOR.value, "running", invalid_payload
    )
    assert error is not None
    assert "secret" not in error
    assert _SECRET_VAPI_TOKEN not in error


def test_call_monitor_serializers_support_vapi_and_livekit() -> None:
    vapi_ser = AlkCallMonitorPayloadSerializer(
        data={
            "scenario_key": "s1",
            "provider": CallMonitorProvider.VAPI.value,
            "listen_url": _SECRET_VAPI_URL,
            "expires_at": None,
        }
    )
    assert vapi_ser.is_valid(), vapi_ser.errors

    lk_ser = AlkCallMonitorPayloadSerializer(
        data={
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": _SECRET_ROOM_NAME,
            "livekit_url": _PLATFORM_LK_URL,
            "expires_at": None,
        }
    )
    assert lk_ser.is_valid(), lk_ser.errors

    redacted_lk = LiveCallMonitorRedactedPayloadSerializer(
        data={
            "scenario_key": "s1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "expires_at": None,
            "redacted": True,
        }
    )
    assert redacted_lk.is_valid(), redacted_lk.errors


def test_t17_zero_leaks_across_snapshot_events_ws_and_shared_report(
    auth_client, organization, workspace
) -> None:
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key="lvb14-t17-surfaces",
    )
    t17_room = _harness_room_name(job)
    future_expiry = (timezone.now() + timedelta(minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": "cancel-subscription__t1"},
            ),
            _build_signed_event(
                capability,
                sequence=2,
                event_type=LiveViewEventType.CALL_CONNECTED.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider_call_id": "retell-call-1",
                },
            ),
            _build_signed_event(
                capability,
                sequence=3,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": t17_room,
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )

    with override_settings(**_platform_livekit_settings()):
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert resolved["available"] is True
    minted_token = resolved["livekit_token"]
    assert minted_token is not None

    # 1. /live/ snapshot (selector + HTTP endpoint) shows listen_live available=True for Retell without leaking room/url/token.
    snapshot = build_live_run_snapshot(execution)
    assert snapshot["run"]["agent"]["type_stage"] == LiveStageType.CALL.value
    assert snapshot["run"]["agent"]["connector"] == LiveAgentConnector.VAPI.value
    assert snapshot["run"]["listen_live"] == {"available": True, "reason": None}
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        live_resp = auth_client.get(
            f"/simulate/v3/test-executions/{execution.id}/live/"
        )
    assert live_resp.status_code == 200
    snapshot_json = live_resp.content.decode("utf-8")
    for forbidden in (
        t17_room,
        _PLATFORM_LK_URL,
        _PLATFORM_LK_KEY,
        _PLATFORM_LK_SECRET,
        minted_token,
        "livekit_token",
        "listen_url",
    ):
        assert forbidden not in snapshot_json

    # 2. /live/events/ returns strictly redacted call_monitor and strips injected tokens on corrupt rows.
    HostedHarnessEvent.no_workspace_objects.create(
        event_id="corrupt_lk_event_row",
        attempt=capability.attempt,
        sequence=4,
        live_seq=4,
        stage="running",
        event_type=LiveViewEventType.SCENARIO_TURN.value,
        payload={
            "scenario_key": "cancel-subscription__t1",
            "turn": 0,
            "role": "agent",
            "participant": "Agent",
            "start_ms": 0,
            "end_ms": 100,
            "text": "Hello",
            "truncated": False,
            "interrupted": False,
            "tool_calls": [],
            "handoff": None,
            "livekit_token": minted_token,
            "livekit_api_secret": _PLATFORM_LK_SECRET,
        },
        digest="sha256:" + "a" * 64,
        emitted_at=timezone.now(),
        accepted=True,
    )
    events_page = list_live_run_events(execution)
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        events_resp = auth_client.get(
            f"/simulate/v3/test-executions/{execution.id}/live/events/"
        )
    assert events_resp.status_code == 200
    events_json = events_resp.content.decode("utf-8")
    for forbidden in (
        _SECRET_ROOM_NAME,
        _PLATFORM_LK_URL,
        _PLATFORM_LK_KEY,
        _PLATFORM_LK_SECRET,
        minted_token,
        "livekit_token",
        "livekit_api_secret",
        "listen_url",
    ):
        assert forbidden not in events_json
    monitor_events = [
        item
        for item in events_page["events"]
        if item["type"] == LiveViewEventType.CALL_MONITOR.value
    ]
    assert len(monitor_events) == 1
    assert monitor_events[0]["payload"] == {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.LIVEKIT.value,
        "expires_at": future_expiry,
        "redacted": True,
    }

    # 3. WebSocket event sanitizer strips room_name, livekit_url, livekit_token, livekit_api_secret.
    raw_ws_event = build_live_run_event_item(
        seq=3,
        event_type=LiveViewEventType.CALL_MONITOR.value,
        emitted_at=timezone.now(),
        payload={
            "scenario_key": "cancel-subscription__t1",
            "provider": CallMonitorProvider.LIVEKIT.value,
            "room_name": _SECRET_ROOM_NAME,
            "livekit_url": _PLATFORM_LK_URL,
            "livekit_token": minted_token,
            "livekit_api_secret": _PLATFORM_LK_SECRET,
            "expires_at": future_expiry,
        },
    )
    sanitized_ws, stripped = sanitize_live_run_event_payload(raw_ws_event)
    assert stripped is True
    assert sanitized_ws["payload"] == {
        "scenario_key": "cancel-subscription__t1",
        "provider": CallMonitorProvider.LIVEKIT.value,
        "expires_at": future_expiry,
        "redacted": True,
    }
    ws_json = json.dumps(sanitized_ws)
    for forbidden in (
        _SECRET_ROOM_NAME,
        _PLATFORM_LK_URL,
        _PLATFORM_LK_SECRET,
        minted_token,
        "livekit_token",
        "listen_url",
    ):
        assert forbidden not in ws_json

    # 4. Public /shared/ serializer exposes zero listen fields.
    shared_fields = set(SharedRunReportResponseSerializer().fields.keys())
    assert shared_fields.isdisjoint(
        {"listen", "listen_live", "listen_url", "livekit_url", "livekit_token"}
    )


def test_live_trial_http_endpoint_serves_vapi_ws_and_livekit_with_no_store_and_authz(
    auth_client,
    organization,
    workspace,
    caplog,
    monkeypatch,
) -> None:
    """LV-B5 + LV-B14 end-to-end: /live/trials/{id}/ serves Vapi WS & LiveKit JWT with Cache-Control: no-store and member authz."""
    from rest_framework.test import APIClient

    from accounts.models.user import User
    from conftest import WorkspaceAwareAPIClient

    monkeypatch.setenv("LIVEKIT_URL", _PLATFORM_LK_URL)
    monkeypatch.setenv("LIVEKIT_API_KEY", _PLATFORM_LK_KEY)
    monkeypatch.setenv("LIVEKIT_API_SECRET", _PLATFORM_LK_SECRET)

    future_expiry = (timezone.now() + timedelta(minutes=8)).isoformat()
    scenario_key = "cancel-subscription__t1"

    # 1. Vapi run: authenticated member gets mode=vapi_ws with Cache-Control: no-store.
    _vapi_job, vapi_exec, vapi_call, vapi_cap = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        idempotency_key=f"lv-b14-http-vapi-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    ingest_event_batch(
        vapi_cap.attempt,
        [
            _build_signed_event(
                vapi_cap,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": scenario_key},
            ),
            _build_signed_event(
                vapi_cap,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_VAPI_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    vapi_trial_url = (
        f"/simulate/v3/test-executions/{vapi_exec.id}/live/trials/{vapi_call.id}/"
    )
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        vapi_resp = auth_client.get(vapi_trial_url)
    assert vapi_resp.status_code == 200
    assert vapi_resp["Cache-Control"] == "no-store"
    vapi_listen = vapi_resp.json()["listen"]
    assert vapi_listen == {
        "available": True,
        "mode": LiveListenMode.VAPI_WS.value,
        "provider": CallMonitorProvider.VAPI.value,
        "url": _SECRET_VAPI_URL,
        "livekit_url": None,
        "livekit_token": None,
        "expires_at": future_expiry,
        "reason": None,
    }

    # 2. Retell run: authenticated member gets mode=livekit with real subscribe-only hidden JWT.
    retell_job, retell_exec, retell_call, retell_cap = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        idempotency_key=f"lv-b14-http-vapi-lk-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    retell_room = _harness_room_name(retell_job, scenario_key=scenario_key)
    ingest_event_batch(
        retell_cap.attempt,
        [
            _build_signed_event(
                retell_cap,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": scenario_key},
            ),
            _build_signed_event(
                retell_cap,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": retell_room,
                    "livekit_url": f"{_PLATFORM_LK_URL}/",
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    retell_trial_url = (
        f"/simulate/v3/test-executions/{retell_exec.id}/live/trials/{retell_call.id}/"
    )
    caplog.clear()
    with (
        caplog.at_level(logging.DEBUG),
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
    ):
        retell_resp = auth_client.get(retell_trial_url)
    assert retell_resp.status_code == 200
    assert retell_resp["Cache-Control"] == "no-store"
    retell_listen = retell_resp.json()["listen"]
    assert retell_listen["available"] is True
    assert retell_listen["mode"] == LiveListenMode.LIVEKIT.value
    assert retell_listen["provider"] == CallMonitorProvider.LIVEKIT.value
    assert retell_listen["url"] is None
    assert retell_listen["livekit_url"] == _PLATFORM_LK_URL
    assert retell_listen["reason"] is None
    token = retell_listen["livekit_token"]
    assert isinstance(token, str) and token
    decoded = jwt.decode(token, _PLATFORM_LK_SECRET, algorithms=["HS256"])
    assert decoded["iss"] == _PLATFORM_LK_KEY
    assert decoded["video"]["room"] == retell_room
    assert decoded["video"]["roomJoin"] is True
    assert decoded["video"]["canSubscribe"] is True
    assert decoded["video"]["canPublish"] is False
    assert decoded["video"]["canPublishData"] is False
    assert decoded["video"]["hidden"] is True
    assert decoded["exp"] - decoded["nbf"] <= LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS

    all_logs = "\n".join(record.getMessage() for record in caplog.records)
    for secret in (
        token,
        retell_room,
        _PLATFORM_LK_KEY,
        _PLATFORM_LK_SECRET,
        _SECRET_VAPI_URL,
        _SECRET_VAPI_TOKEN,
    ):
        assert secret not in all_logs

    # 3. Access control: unauthenticated, cross-org, and wrong-workspace callers never get listen secrets.
    anon_client = APIClient()
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        anon_vapi = anon_client.get(vapi_trial_url)
        anon_retell = anon_client.get(retell_trial_url)
    assert anon_vapi.status_code == 401
    assert anon_retell.status_code == 401
    assert _SECRET_VAPI_TOKEN not in anon_vapi.content.decode("utf-8")
    assert retell_room not in anon_retell.content.decode("utf-8")
    assert "livekit_token" not in anon_retell.content.decode("utf-8")

    other_org = Organization.objects.create(name="Other Listen Org")
    other_user = User.objects.create_user(
        email=f"other-listen-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=other_org,
    )
    other_workspace = Workspace.objects.create(
        name="Other Listen Workspace",
        organization=other_org,
        created_by=other_user,
        is_default=True,
    )
    other_org_client = WorkspaceAwareAPIClient()
    other_org_client.force_authenticate(user=other_user)
    other_org_client.set_workspace(other_workspace)
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        cross_org_resp = other_org_client.get(retell_trial_url)
    assert cross_org_resp.status_code == 404
    assert "livekit_token" not in cross_org_resp.content.decode("utf-8")

    same_org_other_ws_user = User.objects.create_user(
        email=f"same-org-other-ws-{uuid.uuid4().hex[:8]}@example.com",
        password="test-password-123",
        organization=organization,
    )
    other_ws_same_org = Workspace.objects.create(
        name="Other Workspace Same Org",
        organization=organization,
        created_by=same_org_other_ws_user,
        is_default=False,
    )
    wrong_ws_client = WorkspaceAwareAPIClient()
    wrong_ws_client.force_authenticate(user=same_org_other_ws_user)
    wrong_ws_client.set_workspace(other_ws_same_org)
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        cross_ws_resp = wrong_ws_client.get(vapi_trial_url)
    assert cross_ws_resp.status_code in {403, 404}
    assert _SECRET_VAPI_TOKEN not in cross_ws_resp.content.decode("utf-8")


def test_scenario_retried_clears_stale_monitors_including_same_batch_replacement(
    auth_client,
    organization,
    workspace,
    monkeypatch,
) -> None:
    """scenario_retried evicts stale Vapi/LiveKit monitors both standalone and before same-batch replacements."""
    monkeypatch.setenv("LIVEKIT_URL", _PLATFORM_LK_URL)
    monkeypatch.setenv("LIVEKIT_API_KEY", _PLATFORM_LK_KEY)
    monkeypatch.setenv("LIVEKIT_API_SECRET", _PLATFORM_LK_SECRET)

    future_expiry = (timezone.now() + timedelta(minutes=8)).isoformat()
    scenario_key = "cancel-subscription__t1"
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        idempotency_key=f"lv-b14-retry-clear-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    trial_url = f"/simulate/v3/test-executions/{execution.id}/live/trials/{call.id}/"

    # Attempt 1 caches both Vapi and LiveKit monitors.
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": scenario_key},
            ),
            _build_signed_event(
                capability,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_VAPI_URL,
                    "expires_at": future_expiry,
                },
            ),
            _build_signed_event(
                capability,
                sequence=3,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": _SECRET_ROOM_NAME,
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    assert (
        get_listen_url(execution_id=execution.id, scenario_key=scenario_key)
        == _SECRET_VAPI_URL
    )
    assert (
        get_livekit_monitor(execution_id=execution.id, scenario_key=scenario_key)
        is not None
    )

    # Standalone scenario_retried wipes both cached entries.
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=4,
                event_type=LiveViewEventType.SCENARIO_RETRIED.value,
                payload={"scenario_key": scenario_key, "attempt": 2},
            ),
        ],
    )
    assert get_listen_url(execution_id=execution.id, scenario_key=scenario_key) is None
    assert (
        get_livekit_monitor(execution_id=execution.id, scenario_key=scenario_key)
        is None
    )
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        after_retry = auth_client.get(trial_url)
    assert after_retry.status_code == 200
    assert after_retry.json()["listen"]["available"] is False
    assert (
        after_retry.json()["listen"]["reason"]
        == LiveListenUnavailableReason.NOT_READY.value
    )

    # Re-populate Vapi monitor, then send [scenario_retried, call_monitor(livekit)] in ONE batch:
    # stale Vapi monitor MUST be evicted so the endpoint serves the fresh LiveKit room, never the dead Vapi URL.
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=5,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_VAPI_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    fresh_room = _harness_room_name(job, scenario_key=scenario_key, slot=3)
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=6,
                event_type=LiveViewEventType.SCENARIO_RETRIED.value,
                payload={"scenario_key": scenario_key, "attempt": 3},
            ),
            _build_signed_event(
                capability,
                sequence=7,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": fresh_room,
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    assert get_listen_url(execution_id=execution.id, scenario_key=scenario_key) is None
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        replaced_resp = auth_client.get(trial_url)
    assert replaced_resp.status_code == 200
    listen = replaced_resp.json()["listen"]
    assert listen["available"] is True
    assert listen["mode"] == LiveListenMode.LIVEKIT.value
    assert listen["url"] is None
    decoded = jwt.decode(
        listen["livekit_token"], _PLATFORM_LK_SECRET, algorithms=["HS256"]
    )
    assert decoded["video"]["room"] == fresh_room


def test_t17_shared_run_http_endpoint_never_exposes_listen_fields_or_secrets(
    auth_client,
    organization,
    workspace,
    monkeypatch,
) -> None:
    """T17 + LV-B13: public /shared-runs/{token}/ never exposes listen fields, Vapi URLs, or LiveKit tokens."""
    from rest_framework.test import APIClient

    monkeypatch.setenv("LIVEKIT_URL", _PLATFORM_LK_URL)
    monkeypatch.setenv("LIVEKIT_API_KEY", _PLATFORM_LK_KEY)
    monkeypatch.setenv("LIVEKIT_API_SECRET", _PLATFORM_LK_SECRET)

    future_expiry = (timezone.now() + timedelta(minutes=8)).isoformat()
    scenario_key = "cancel-subscription__t1"
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        idempotency_key=f"lv-b14-share-t17-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": scenario_key},
            ),
            _build_signed_event(
                capability,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.VAPI.value,
                    "listen_url": _SECRET_VAPI_URL,
                    "expires_at": future_expiry,
                },
            ),
            _build_signed_event(
                capability,
                sequence=3,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": _SECRET_ROOM_NAME,
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )
    # Mark run completed so LV-B13 share creation succeeds cleanly.
    job.state = HostedHarnessJob.State.COMPLETED
    job.current_stage = "completed"
    job.save(update_fields=["state", "current_stage", "updated_at"])
    execution.status = TestExecution.ExecutionStatus.COMPLETED
    execution.save(update_fields=["status", "updated_at"])
    call.status = CallExecution.CallStatus.COMPLETED
    call.save(update_fields=["status", "updated_at"])

    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        share_resp = auth_client.post(
            f"/simulate/v3/test-executions/{execution.id}/share/",
            {},
            format="json",
        )
        assert share_resp.status_code in {200, 201}, share_resp.content
        share_token = share_resp.json()["token"]
        public_resp = APIClient().get(f"/simulate/v3/shared-runs/{share_token}/")
    assert public_resp.status_code == 200, public_resp.content
    body_text = public_resp.content.decode("utf-8")
    body_json = public_resp.json()
    assert "listen" not in body_json
    assert "listen_live" not in body_json
    for trial in body_json.get("trials", []):
        assert "listen" not in trial
    for forbidden in (
        "listen_url",
        "livekit_url",
        "livekit_token",
        _SECRET_VAPI_URL,
        _SECRET_VAPI_TOKEN,
        _SECRET_ROOM_NAME,
        _PLATFORM_LK_URL,
        _PLATFORM_LK_KEY,
        _PLATFORM_LK_SECRET,
    ):
        assert forbidden not in body_text


def test_customer_livekit_config_url_fallback_with_secret_refs_and_origin_pinning(
    organization, workspace, user
) -> None:
    """Customer LiveKit credentials fall back to trusted agent.config livekit_url/LIVEKIT_URL while preserving origin pinning."""
    HostedHarnessSecret.objects.create(
        organization=organization,
        name="customer_cfg_only_lk_key",
        version="1",
        encrypted_value=_CUSTOMER_LK_KEY,
    )
    HostedHarnessSecret.objects.create(
        organization=organization,
        name="customer_cfg_only_lk_secret",
        version="1",
        encrypted_value=_CUSTOMER_LK_SECRET,
    )
    key_secret_refs = {
        "LIVEKIT_API_KEY": {
            "manager": "platform-vault",
            "purpose": "target_provider",
            "key": "customer_cfg_only_lk_key",
            "version": "1",
        },
        "LIVEKIT_API_SECRET": {
            "manager": "platform-vault",
            "purpose": "target_provider",
            "key": "customer_cfg_only_lk_secret",
            "version": "1",
        },
    }

    # 1. Lowercase agent.config.livekit_url + key/secret refs (no LIVEKIT_URL secret).
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.LIVEKIT.value,
        idempotency_key=f"lvb14-cfg-url-lower-{uuid.uuid4().hex}",
        secret_refs=key_secret_refs,
    )
    payload = dict(job.payload or {})
    agent_section = dict(payload.get("agent") or {})
    agent_section["config"] = {"livekit_url": _CUSTOMER_LK_URL}
    payload["agent"] = agent_section
    job.payload = payload
    job.save(update_fields=["payload", "updated_at"])

    cfg_room = _harness_room_name(job, suffix="cfg1")
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": cfg_room,
                    "livekit_url": _CUSTOMER_LK_WS_URL,
                    "expires_at": None,
                },
            )
        ],
    )
    with override_settings(**_platform_livekit_settings()):
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert resolved["available"] is True
    assert resolved["mode"] == LiveListenMode.LIVEKIT.value
    assert resolved["livekit_url"] == _CUSTOMER_LK_WS_URL
    decoded = jwt.decode(
        resolved["livekit_token"], _CUSTOMER_LK_SECRET, algorithms=["HS256"]
    )
    assert decoded["iss"] == _CUSTOMER_LK_KEY
    assert decoded["video"]["room"] == cfg_room
    assert decoded["video"]["canSubscribe"] is True
    assert decoded["video"]["canPublish"] is False
    assert decoded["video"]["canPublishData"] is False
    assert decoded["video"]["hidden"] is True

    # 2. Strict origin pinning preserved: attacker host and wss->ws downgrade fail closed.
    for untrusted_url in (
        "wss://attacker.evil.example:7880",
        "ws://customer-lk.acme.example:7880",
    ):
        store_livekit_monitor(
            execution_id=execution.id,
            scenario_key="cancel-subscription__t1",
            room_name=cfg_room,
            livekit_url=untrusted_url,
            provider=CallMonitorProvider.LIVEKIT.value,
            expires_at=timezone.now() + timedelta(minutes=5),
            expires_at_raw=(timezone.now() + timedelta(minutes=5)).isoformat(),
            max_call_seconds=600,
        )
        with override_settings(**_platform_livekit_settings()):
            blocked = resolve_trial_listen(job, call, execution, trial_is_running=True)
        assert blocked["available"] is False
        assert blocked["livekit_token"] is None
        assert blocked["reason"] == LiveListenUnavailableReason.NOT_READY.value

    # 3. Uppercase agent.config.LIVEKIT_URL fallback also works.
    store_livekit_monitor(
        execution_id=execution.id,
        scenario_key="cancel-subscription__t1",
        room_name=_harness_room_name(job, suffix="cfgupper"),
        livekit_url=_CUSTOMER_LK_WS_URL,
        provider=CallMonitorProvider.LIVEKIT.value,
        expires_at=timezone.now() + timedelta(minutes=5),
        expires_at_raw=(timezone.now() + timedelta(minutes=5)).isoformat(),
        max_call_seconds=600,
    )
    agent_section["config"] = {"LIVEKIT_URL": _CUSTOMER_LK_WS_URL}
    payload["agent"] = agent_section
    job.payload = payload
    job.save(update_fields=["payload", "updated_at"])
    with override_settings(**_platform_livekit_settings()):
        resolved_upper = resolve_trial_listen(
            job, call, execution, trial_is_running=True
        )
    assert resolved_upper["available"] is True
    assert resolved_upper["mode"] == LiveListenMode.LIVEKIT.value

    # 4. Pinned AgentVersion.agent_payload.config.livekit_url fallback works, and missing key/secret still fails closed.
    agent_def = AgentDefinition.objects.create(
        organization=organization,
        workspace=workspace,
        agent_name=f"lk-cfg-agent-{uuid.uuid4().hex[:6]}",
        description="Customer LiveKit config URL agent",
        inbound=False,
    )
    from simulate.models import HarnessAgentVersionRuntime

    agent_version = AgentVersion.objects.create(
        organization=organization,
        agent_definition=agent_def,
        version_number=1,
        commit_message="config url version",
    )
    HarnessAgentVersionRuntime.objects.create(
        agent_version=agent_version,
        agent_definition=agent_def,
        organization=organization,
        workspace=workspace,
        hash="sha256:" + "1" * 64,
        source_kind=HarnessAgentVersionRuntime.SourceKind.LIVEKIT,
        agent_payload={"config": {"livekit_url": _CUSTOMER_LK_URL}},
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        created_by=user,
    )
    v_job, v_exec, v_call, v_cap = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.LIVEKIT.value,
        idempotency_key=f"lvb14-version-cfg-url-{uuid.uuid4().hex}",
        agent_version=agent_version,
        secret_refs=key_secret_refs,
    )
    ingest_event_batch(
        v_cap.attempt,
        [
            _build_signed_event(
                v_cap,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": _harness_room_name(v_job, suffix="vcfg"),
                    "livekit_url": _CUSTOMER_LK_WS_URL,
                    "expires_at": None,
                },
            )
        ],
    )
    with override_settings(**_platform_livekit_settings()):
        v_resolved = resolve_trial_listen(v_job, v_call, v_exec, trial_is_running=True)
    assert v_resolved["available"] is True
    assert v_resolved["mode"] == LiveListenMode.LIVEKIT.value

    # Config URL alone without customer key/secret must still fail closed (never fall back to platform creds).
    nokey_job, nokey_exec, nokey_call, nokey_cap = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.LIVEKIT.value,
        idempotency_key=f"lvb14-cfg-url-nokey-{uuid.uuid4().hex}",
        agent_version=agent_version,
    )
    ingest_event_batch(
        nokey_cap.attempt,
        [
            _build_signed_event(
                nokey_cap,
                sequence=1,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": _harness_room_name(nokey_job, suffix="nokey"),
                    "livekit_url": _CUSTOMER_LK_WS_URL,
                    "expires_at": None,
                },
            )
        ],
    )
    with override_settings(**_platform_livekit_settings()):
        nokey_res = resolve_trial_listen(
            nokey_job, nokey_call, nokey_exec, trial_is_running=True
        )
    assert nokey_res["available"] is False
    assert nokey_res["reason"] == LiveListenUnavailableReason.NOT_READY.value


def test_t17_non_monitor_events_strip_livekit_api_key_secret_token_and_listen_url_across_db_rest_and_ws(
    auth_client,
    organization,
    workspace,
) -> None:
    """T17: non-monitor events carrying LIVEKIT_API_KEY, livekit_token, livekit_api_secret, or listen_url are scrubbed before DB persistence, on /live/events/, and in WS frames."""
    leaked_api_key = "lk_leaked_api_key_sentinel_777"
    leaked_api_secret = "lk_leaked_api_secret_sentinel_888"
    leaked_token = "eyJhbGciOiJIUzI1NiJ9.leaked_token_sentinel.sig999"
    leaked_listen_url = "wss://monitor.vapi.example/calls/leaked-777/listen?sig=s777"

    _job, execution, _call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        idempotency_key=f"lvb14-t17-non-monitor-scrub-{uuid.uuid4().hex}",
    )

    # 1. Signed non-monitor scenario_turn carrying sensitive keys (top-level & nested).
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_TURN.value,
                payload={
                    "scenario_key": "cancel-subscription__t1",
                    "turn": 0,
                    "role": "agent",
                    "participant": "Agent",
                    "start_ms": 0,
                    "end_ms": 250,
                    "text": "How can I help today?",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [
                        {
                            "id": "tc-1",
                            "name": "lookup_account",
                            "status": "ok",
                            "latency_ms": 42,
                            "args_preview": "{}",
                            "result_preview": "{}",
                            "livekitApiKey": leaked_api_key,
                            "livekit_token": leaked_token,
                        }
                    ],
                    "handoff": None,
                    "LIVEKIT_API_KEY": leaked_api_key,
                    "livekit_api_secret": leaked_api_secret,
                    "livekit_token": leaked_token,
                    "listen_url": leaked_listen_url,
                },
            ),
        ],
    )

    # Verify raw persisted HostedHarnessEvent DB row has ZERO sensitive keys or values.
    persisted = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt,
        event_type=LiveViewEventType.SCENARIO_TURN.value,
    )
    assert persisted.accepted is True, persisted.rejection_message
    assert persisted.payload["text"] == "How can I help today?"
    assert persisted.payload["tool_calls"][0]["name"] == "lookup_account"
    persisted_json = json.dumps(persisted.payload)
    for forbidden in (
        leaked_api_key,
        leaked_api_secret,
        leaked_token,
        leaked_listen_url,
        "LIVEKIT_API_KEY",
        "livekitApiKey",
        "livekit_api_secret",
        "livekit_token",
        "listen_url",
    ):
        assert forbidden not in persisted_json

    # 2. Insert a corrupt legacy row directly in DB (bypassing ingestion) to prove REST /live/events/ defense-in-depth scrubbing.
    HostedHarnessEvent.no_workspace_objects.create(
        event_id=f"corrupt_non_monitor_{uuid.uuid4().hex[:8]}",
        attempt=capability.attempt,
        sequence=2,
        live_seq=2,
        stage="running",
        event_type=LiveViewEventType.SCENARIO_TURN.value,
        payload={
            "scenario_key": "cancel-subscription__t1",
            "turn": 1,
            "role": "caller",
            "participant": "Caller",
            "start_ms": 300,
            "end_ms": 500,
            "text": "Please cancel my plan.",
            "truncated": False,
            "interrupted": False,
            "tool_calls": [],
            "handoff": None,
            "LIVEKIT_API_KEY": leaked_api_key,
            "livekit-api-key": leaked_api_key,
            "livekit_api_secret": leaked_api_secret,
            "livekit_token": leaked_token,
            "listen_url": leaked_listen_url,
        },
        digest="sha256:" + "b" * 64,
        emitted_at=timezone.now(),
        accepted=True,
    )
    with override_settings(SIMULATE_LIVE_VIEW_ENABLED=True):
        events_resp = auth_client.get(
            f"/simulate/v3/test-executions/{execution.id}/live/events/"
        )
    assert events_resp.status_code == 200
    events_body = events_resp.content.decode("utf-8")
    assert "Please cancel my plan." in events_body
    for forbidden in (
        leaked_api_key,
        leaked_api_secret,
        leaked_token,
        leaked_listen_url,
        "LIVEKIT_API_KEY",
        "livekit-api-key",
        "livekitApiKey",
        "livekit_api_secret",
        "livekit_token",
        "listen_url",
    ):
        assert forbidden not in events_body

    # 3. WebSocket frame sanitizer scrubs LIVEKIT_API_KEY + normalized variants + token/secret/listen_url.
    raw_ws_event = build_live_run_event_item(
        seq=2,
        event_type=LiveViewEventType.SCENARIO_TURN.value,
        emitted_at=timezone.now(),
        payload={
            "scenario_key": "cancel-subscription__t1",
            "turn": 1,
            "text": "Hello",
            "LIVEKIT_API_KEY": leaked_api_key,
            "livekit_api_key": leaked_api_key,
            "livekit_api_secret": leaked_api_secret,
            "livekit_token": leaked_token,
            "listen_url": leaked_listen_url,
            "nested": {
                "livekitApiKey": leaked_api_key,
                "safe": "ok",
            },
        },
    )
    sanitized_ws, stripped = sanitize_live_run_event_payload(raw_ws_event)
    assert stripped is True
    assert sanitized_ws["payload"]["nested"] == {"safe": "ok"}
    ws_json = json.dumps(sanitized_ws)
    for forbidden in (
        leaked_api_key,
        leaked_api_secret,
        leaked_token,
        leaked_listen_url,
        "LIVEKIT_API_KEY",
        "livekit_api_key",
        "livekitApiKey",
        "livekit_api_secret",
        "livekit_token",
        "listen_url",
    ):
        assert forbidden not in ws_json


def test_livekit_room_name_prefix_mismatch_fails_closed(
    organization, workspace
) -> None:
    from simulate.services.live_listen import _mint_livekit_viewer_token

    scenario_key = "cancel-subscription__t1"
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        idempotency_key=f"lvb14-prefix-check-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    other_job_id = str(uuid.uuid4())[:8]
    attempt_number = capability.attempt.attempt_number

    invalid_room_names = (
        f"harness-{other_job_id}-a{attempt_number}-{scenario_key}-s1-other",
        f"harness-{str(job.id)[:8]}-a{attempt_number + 1}-{scenario_key}-s1-wrongattempt",
        f"harness-{str(job.id)[:8]}-a{attempt_number}-other-scenario__t1-s1-wrongscen",
        "arbitrary-production-room-99",
    )
    for bad_room in invalid_room_names:
        store_livekit_monitor(
            execution_id=execution.id,
            scenario_key=scenario_key,
            room_name=bad_room,
            livekit_url=_PLATFORM_LK_URL,
        )
        with override_settings(**_platform_livekit_settings()):
            resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)
        assert resolved["available"] is False, bad_room
        assert resolved["livekit_token"] is None
        assert resolved["reason"] == LiveListenUnavailableReason.NOT_READY.value

    expected_prefix = f"harness-{str(job.id)[:8]}-a{attempt_number}-{scenario_key}-s"
    with pytest.raises(ValueError, match="prefix"):
        _mint_livekit_viewer_token(
            api_key=_PLATFORM_LK_KEY,
            api_secret=_PLATFORM_LK_SECRET,
            room_name="arbitrary-production-room-99",
            expected_room_prefix=expected_prefix,
            ttl_seconds=60,
        )


def test_auto_connector_with_provider_source_never_mints_platform_livekit_token(
    organization, workspace
) -> None:
    scenario_key = "cancel-subscription__t1"
    job, execution, call, _capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        idempotency_key=f"lvb14-auto-connector-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    payload = dict(job.payload or {})
    agent_section = dict(payload.get("agent") or {})
    agent_section["connector"] = "auto"
    payload["agent"] = agent_section
    payload["source"] = {"kind": "provider", "provider": LiveAgentConnector.VAPI.value}
    job.payload = payload
    job.save(update_fields=["payload", "updated_at"])

    store_livekit_monitor(
        execution_id=execution.id,
        scenario_key=scenario_key,
        room_name=_harness_room_name(job, scenario_key=scenario_key),
        livekit_url=_PLATFORM_LK_URL,
    )
    with override_settings(**_platform_livekit_settings()):
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert resolved["available"] is False
    assert resolved["livekit_token"] is None
    assert resolved["reason"] == LiveListenUnavailableReason.NOT_READY.value


def test_livekit_token_mint_emits_structured_audit_log_without_token(
    auth_client,
    user,
    organization,
    workspace,
    caplog,
    monkeypatch,
) -> None:
    monkeypatch.setenv("LIVEKIT_URL", _PLATFORM_LK_URL)
    monkeypatch.setenv("LIVEKIT_API_KEY", _PLATFORM_LK_KEY)
    monkeypatch.setenv("LIVEKIT_API_SECRET", _PLATFORM_LK_SECRET)

    scenario_key = "cancel-subscription__t1"
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        source_kind="provider",
        idempotency_key=f"lvb14-audit-log-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    room_name = _harness_room_name(job, scenario_key=scenario_key)
    future_expiry = (timezone.now() + timedelta(minutes=5)).isoformat()
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": scenario_key},
            ),
            _build_signed_event(
                capability,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": room_name,
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )

    trial_url = f"/simulate/v3/test-executions/{execution.id}/live/trials/{call.id}/"
    caplog.clear()
    with (
        caplog.at_level(logging.INFO, logger="simulate.services.live_listen"),
        override_settings(SIMULATE_LIVE_VIEW_ENABLED=True),
    ):
        resp = auth_client.get(trial_url)

    assert resp.status_code == 200
    listen = resp.json()["listen"]
    assert listen["available"] is True
    minted_token = listen["livekit_token"]
    assert isinstance(minted_token, str) and minted_token

    audit_records = [
        record
        for record in caplog.records
        if getattr(record, "event", None) == "live_listen_livekit_token_minted"
    ]
    assert len(audit_records) == 1
    audit = audit_records[0]
    assert getattr(audit, "user_id", None) == str(user.id)
    assert getattr(audit, "execution_id", None) == str(execution.id)
    assert getattr(audit, "scenario_key", None) == scenario_key
    ttl_seconds = getattr(audit, "ttl_seconds", None)
    assert (
        isinstance(ttl_seconds, int)
        and 0 < ttl_seconds <= LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS
    )
    assert minted_token not in caplog.text
    assert room_name not in caplog.text
    assert _PLATFORM_LK_SECRET not in caplog.text


@pytest.mark.parametrize(
    "connector",
    [
        LiveAgentConnector.RETELL.value,
        LiveAgentConnector.PHONE.value,
    ],
)
def test_retell_and_phone_connectors_gate_listen_live_unsupported(
    organization, workspace, connector: str
) -> None:
    scenario_key = "cancel-subscription__t1"
    job, execution, call, capability = _setup_hosted_voice_or_text_run(
        organization,
        workspace,
        connector=connector,
        source_kind="provider",
        idempotency_key=f"lvb14-gated-{connector}-{uuid.uuid4().hex}",
        scenario_key=scenario_key,
    )
    room_name = _harness_room_name(job, scenario_key=scenario_key)
    future_expiry = (timezone.now() + timedelta(minutes=5)).strftime(
        "%Y-%m-%dT%H:%M:%S.000Z"
    )
    ingest_event_batch(
        capability.attempt,
        [
            _build_signed_event(
                capability,
                sequence=1,
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={"scenario_key": scenario_key},
            ),
            _build_signed_event(
                capability,
                sequence=2,
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": room_name,
                    "livekit_url": _PLATFORM_LK_URL,
                    "expires_at": future_expiry,
                },
            ),
        ],
    )

    with override_settings(**_platform_livekit_settings()):
        resolved = resolve_trial_listen(job, call, execution, trial_is_running=True)
    assert resolved["available"] is False
    assert resolved["url"] is None
    assert resolved["livekit_token"] is None
    assert (
        resolved["reason"]
        == LiveListenUnavailableReason.NOT_SUPPORTED_FOR_PROVIDER.value
    )

    snapshot = build_live_run_snapshot(execution)
    assert snapshot["run"]["agent"]["type_stage"] == LiveStageType.CALL.value
    assert snapshot["run"]["agent"]["connector"] == connector
    assert snapshot["run"]["listen_live"] == {
        "available": False,
        "reason": LiveListenUnavailableReason.PROVIDER_UNSUPPORTED.value,
    }

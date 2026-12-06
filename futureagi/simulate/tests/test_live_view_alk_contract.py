"""Contract integration tests between ALK outbound v1.4 and the local platform.

Runs in two modes:
- Default CI mode (without ``ALK_REPO_PATH``): posts exact v1.4 wire envelopes
  and Channel 2 result receipts through the real Django harness endpoints and
  asserts projection into ``GET /live/``, ``GET /live/events/``,
  ``GET /live/trials/{id}/``, ``/shared-runs/{token}/``, and real ASGI
  ``LiveRunConsumer`` WebSocket frames.
- Live ALK mode (``ALK_REPO_PATH=/path/to/agent-learning-kit``): imports the
  real ALK hosted entrypoint, scheduler, outbound adapter, spool, and clients
  and drives ``hosted_entrypoint.run_job()`` against the real local Django
  platform endpoints with a fake world.
"""

from __future__ import annotations

import asyncio
import contextlib
import hashlib
import io
import json
import logging
import os
import sys
import threading
import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from unittest.mock import patch
from urllib.parse import quote, urlsplit

import jwt
import pytest
from channels.routing import URLRouter
from django.core.cache import cache
from django.db import close_old_connections, connections
from django.utils import timezone
from rest_framework import status
from rest_framework.test import APIClient

from accounts.models.organization import Organization
from accounts.models.organization_membership import OrganizationMembership
from accounts.models.user import User
from accounts.models.workspace import Workspace
from accounts.services.token_service import issue_tokens
from conftest import WorkspaceAwareAPIClient
from saml2_auth.tests.ws_helpers import WebsocketCommunicator
from simulate.constants.live_view import (
    PROVIDER_RATE_LIMITED_CODE,
    PROVIDER_RATE_LIMITED_DOMAIN,
    AlkV14EventType,
    CallMonitorProvider,
    LiveAgentConnector,
    LiveListenMode,
    LiveRunStatus,
    LiveToolCallStatus,
    LiveTrialState,
    LiveTrialVerdict,
    LiveTurnRole,
    LiveViewEventType,
    LiveWsFrameType,
)
from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessEvent,
    HostedHarnessJob,
    HostedHarnessSecret,
)
from simulate.models import TestExecution as SimulationTestExecution
from simulate.serializers.live_view import (
    LiveRunEventsResponseSerializer,
    LiveRunSnapshotSerializer,
    LiveTrialEvidenceResponseSerializer,
    LiveWsEventFrameSerializer,
    LiveWsResyncFrameSerializer,
    SharedRunReportResponseSerializer,
)
from simulate.services.canonical_json import canonical_digest, canonical_json_bytes
from simulate.services.hosted_harness import (
    AttemptCapability,
    begin_scenarios,
    create_hosted_job,
    provision_scenarios,
    record_cleanup,
    register_attempt,
)
from simulate.services.live_listen import LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS
from simulate.services.live_listen_cache import (
    get_listen_monitor,
    get_livekit_monitor,
    listen_url_cache_key,
)
from sockets.routing import websocket_urlpatterns
from tfc.constants.levels import Level
from tfc.middleware.jwt_auth import JWTAuthMiddleware

pytestmark = pytest.mark.django_db(transaction=True)

_LIVE_RUN_WS_APPLICATION = JWTAuthMiddleware(URLRouter(websocket_urlpatterns))

_PLATFORM_BASE_URL = "https://platform.example"
_ATTEMPTS_BASE_PATH = "/simulate/api/harness/attempts"
_EVENT_SCHEMA_VERSION = "futureagi.harness-event.v1"
_RESULT_SCHEMA_VERSION = "futureagi.harness-result.v1"
_EVENT_PAYLOAD_MAX_BYTES = 32 * 1024

_SECRET_VAPI_TOKEN = "SECRET_CONTRACT_VAPI_LISTEN_TOKEN_7c3d9e1a"
_SECRET_VAPI_LISTEN_URL = (
    f"wss://monitor.vapi.example/calls/call-contract-1/listen?sig={_SECRET_VAPI_TOKEN}"
)
_SECRET_TURN_API_KEY = "sk-live-contract-secret-value-4f9b2c8e"
_LIVEKIT_ORIGIN_URL = "wss://livekit.contract.example"
_LIVEKIT_TRAILING_SLASH_URL = f"{_LIVEKIT_ORIGIN_URL}/"
_SECRET_LIVEKIT_API_KEY = "lk_contract_api_key_sentinel_8a4b2c"
_SECRET_LIVEKIT_API_SECRET = "lk_contract_api_secret_sentinel_0123456789abcdef987654"

_CI_RECEIPT_CALLER_TEXT = "Authoritative CI receipt caller transcript for invoice 441."
_CI_RECEIPT_AGENT_TEXT = (
    "Authoritative CI receipt agent transcript confirming refund 99."
)
_ALK_RECEIPT_CALLER_TEXT = "Authoritative ALK receipt caller transcript for charge 778."
_ALK_RECEIPT_AGENT_TEXT = (
    "Authoritative ALK receipt agent transcript confirming rf-778."
)
_LATE_LIVE_TURN_TEXT = "Late stale live turn after receipt that must never override."


def _resolve_alk_src_dir() -> Path | None:
    raw_path = os.environ.get("ALK_REPO_PATH", "").strip()
    if not raw_path:
        return None
    repo_root = Path(raw_path).expanduser().resolve()
    src_dir = repo_root / "src"
    if not (src_dir / "fi" / "alk" / "harness" / "hosted_entrypoint.py").is_file():
        raise AssertionError(
            f"ALK_REPO_PATH={raw_path!r} does not contain src/fi/alk/harness/hosted_entrypoint.py"
        )
    return src_dir


def _import_real_alk_modules() -> tuple[Any, Any, Any, Any, Any, Any, Any]:
    src_dir = _resolve_alk_src_dir()
    if src_dir is None:
        pytest.skip(
            "ALK_REPO_PATH is not set; skipping real ALK live-run contract tests"
        )
    src_str = str(src_dir)
    if src_str not in sys.path:
        sys.path.insert(0, src_str)

    from fi.alk.harness import (
        bundle_v2,
        hosted_entrypoint,
        hosted_scheduler,
        outbound,
        process_runtime,
        tool_trace_stream,
    )
    from fi.alk.harness import job as alk_job

    return (
        outbound,
        hosted_entrypoint,
        hosted_scheduler,
        tool_trace_stream,
        alk_job,
        bundle_v2,
        process_runtime,
    )


class _InMemoryStorageResponse:
    def __init__(self, payload: bytes) -> None:
        self._buffer = io.BytesIO(payload)

    def read(self) -> bytes:
        return self._buffer.read()

    def close(self) -> None:
        self._buffer.close()

    def release_conn(self) -> None:
        return None


class _InMemoryStorageClient:
    def __init__(self) -> None:
        self.objects: dict[tuple[str, str], bytes] = {}

    def put_object(
        self,
        *,
        bucket_name: str,
        object_name: str,
        data: Any,
        length: int,
        content_type: str,
    ) -> None:
        del length, content_type
        self.objects[(bucket_name, object_name)] = data.read()

    def get_object(
        self, bucket_name: str, object_name: str
    ) -> _InMemoryStorageResponse:
        return _InMemoryStorageResponse(self.objects[(bucket_name, object_name)])

    def remove_object(self, bucket_name: str, object_name: str) -> None:
        self.objects.pop((bucket_name, object_name), None)


@pytest.fixture(autouse=True)
def _live_view_contract_env(settings: Any) -> Iterator[None]:
    settings.SIMULATE_LIVE_VIEW_ENABLED = True
    settings.SIMULATE_LIVE_VIEW_ORG_IDS = frozenset()
    settings.FRONTEND_BASE_URL = "https://app.futureagi.com"
    settings.CHANNEL_LAYERS = {
        "default": {"BACKEND": "tfc.channel_layers.ThreadSafeInMemoryChannelLayer"}
    }
    cache.clear()
    with patch("simulate.tasks.hosted_harness_usage.schedule_usage_seal"):
        yield
    cache.clear()


def _live_snapshot_url(test_execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{test_execution_id}/live/"


def _live_events_url(test_execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{test_execution_id}/live/events/"


def _live_trial_url(
    test_execution_id: uuid.UUID | str,
    call_execution_id: uuid.UUID | str,
) -> str:
    return (
        f"/simulate/v3/test-executions/{test_execution_id}"
        f"/live/trials/{call_execution_id}/"
    )


def _run_share_url(test_execution_id: uuid.UUID | str) -> str:
    return f"/simulate/v3/test-executions/{test_execution_id}/share/"


def _shared_run_report_url(token: str) -> str:
    return f"/simulate/v3/shared-runs/{token}/"


def _attempt_events_url(attempt_id: uuid.UUID | str) -> str:
    return f"{_ATTEMPTS_BASE_PATH}/{attempt_id}/events/"


def _attempt_results_url(attempt_id: uuid.UUID | str) -> str:
    return f"{_ATTEMPTS_BASE_PATH}/{attempt_id}/results/"


def _attempt_artifact_url(attempt_id: uuid.UUID | str, sha256_hex: str) -> str:
    return f"{_ATTEMPTS_BASE_PATH}/{attempt_id}/artifacts/{sha256_hex}/"


def _guest_client(capability: AttemptCapability) -> APIClient:
    client = APIClient()
    client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {capability.token}",
        HTTP_X_HARNESS_FENCE=capability.fence,
    )
    return client


def _platform_job_payload(
    *,
    connector: str,
    scenario_count: int,
    max_duration_seconds: int = 600,
    secret_refs: dict[str, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "schema_version": "futureagi.harness-job.v1",
        "source": {
            "kind": "remote",
            "endpoint": "https://agent.contract.example",
            "visibility": "public",
        },
        "agent": {
            "connector": connector,
            "config": {"voice_call_timeout_seconds": 300},
            "secret_refs": dict(secret_refs or {}),
        },
        "scenario_count": scenario_count,
        "seed": 42,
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
            "allowed_egress_domains": ["agent.contract.example"],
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
            "max_artifact_bytes": 1024 * 1024,
        },
        "metadata": {},
    }


def _create_livekit_secret_refs(
    organization: Any,
    *,
    prefix: str,
) -> dict[str, dict[str, Any]]:
    url_name = f"{prefix}_lk_url"
    key_name = f"{prefix}_lk_key"
    secret_name = f"{prefix}_lk_secret"
    HostedHarnessSecret.objects.create(
        organization=organization,
        name=url_name,
        version="1",
        encrypted_value=_LIVEKIT_ORIGIN_URL,
    )
    HostedHarnessSecret.objects.create(
        organization=organization,
        name=key_name,
        version="1",
        encrypted_value=_SECRET_LIVEKIT_API_KEY,
    )
    HostedHarnessSecret.objects.create(
        organization=organization,
        name=secret_name,
        version="1",
        encrypted_value=_SECRET_LIVEKIT_API_SECRET,
    )
    return {
        "LIVEKIT_URL": {
            "manager": "platform-vault",
            "purpose": "target_provider",
            "key": url_name,
            "version": "1",
        },
        "LIVEKIT_API_KEY": {
            "manager": "platform-vault",
            "purpose": "target_provider",
            "key": key_name,
            "version": "1",
        },
        "LIVEKIT_API_SECRET": {
            "manager": "platform-vault",
            "purpose": "target_provider",
            "key": secret_name,
            "version": "1",
        },
    }


def _create_provisioned_run(
    organization: Any,
    workspace: Any,
    *,
    connector: str,
    scenario_keys: tuple[str, ...],
    secret_refs: dict[str, dict[str, Any]] | None = None,
) -> tuple[
    HostedHarnessJob, AttemptCapability, SimulationTestExecution, dict[str, str]
]:
    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(
            connector=connector,
            scenario_count=len(scenario_keys),
            secret_refs=secret_refs,
        ),
        idempotency_key=f"lv-q5-{connector}-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    provisioned = provision_scenarios(
        capability.attempt,
        {
            "operation": "provision",
            "name": f"Contract suite ({connector})",
            "modality": "voice",
            "personas": [
                {
                    "scenario_key": scenario_key,
                    "name": f"Persona {scenario_key}",
                    "role": "customer",
                    "situation": f"Contract scenario {scenario_key}",
                    "outcome": "Resolve cleanly",
                }
                for scenario_key in scenario_keys
            ],
        },
    )
    result_block = provisioned["result"]
    scenario_ids_by_key = {
        entry["scenario_key"]: str(entry["scenario_id"])
        for entry in result_block["scenarios"]
    }
    capability.attempt.job.refresh_from_db()
    begun = begin_scenarios(
        capability.attempt,
        {
            "operation": "begin",
            "run_test_id": result_block["run_test_id"],
            "scenario_keys": list(scenario_keys),
        },
    )
    execution = SimulationTestExecution.no_workspace_objects.get(
        id=begun["result"]["test_execution_id"]
    )
    job.refresh_from_db()
    return job, capability, execution, scenario_ids_by_key


def _format_rfc3339_millis(timestamp: datetime) -> str:
    utc_value = timestamp.astimezone(UTC)
    return (
        utc_value.strftime("%Y-%m-%dT%H:%M:%S.")
        + f"{utc_value.microsecond // 1000:03d}Z"
    )


def _build_wire_event(
    *,
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    sequence: int,
    stage: str,
    event_type: str,
    payload: dict[str, Any],
    emitted_at: datetime,
) -> dict[str, Any]:
    return {
        "event_id": f"evt_{attempt.attempt_number}_{sequence}_{uuid.uuid4().hex[:8]}",
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": sequence,
        "emitted_at": _format_rfc3339_millis(emitted_at),
        "stage": stage,
        "type": event_type,
        "payload": payload,
        "digest": canonical_digest(payload),
    }


def _build_wire_receipt(
    *,
    job: HostedHarnessJob,
    attempt: HostedHarnessAttempt,
    scenario_key: str,
    scenario_id: str,
    status_value: str,
    turns: int | None,
    started_at: datetime,
    ended_at: datetime,
    transcript_artifact: str | None = None,
    failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    call_block = (
        {
            "started_at": _format_rfc3339_millis(started_at),
            "ended_at": _format_rfc3339_millis(ended_at),
            "duration_ms": max(1, int((ended_at - started_at).total_seconds() * 1000)),
            "turns": turns,
            "transcript_artifact": transcript_artifact,
            "recording_artifacts": [],
        }
        if turns is not None
        else None
    )
    sub_goals = (
        [
            {
                "name": "verify_resolution",
                "held": status_value == "passed",
                "reason": "verified",
                "judged": True,
            }
        ]
        if status_value in {"passed", "failed"}
        else [
            {
                "name": "verify_resolution",
                "held": None,
                "reason": "interrupted before grading",
                "judged": False,
            }
        ]
    )
    body: dict[str, Any] = {
        "schema_version": _RESULT_SCHEMA_VERSION,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_key": scenario_key,
        "scenario_id": scenario_id,
        "scenario_attempt": 1,
        "world_index": 0,
        "status": status_value,
        "sub_goals": sub_goals,
        "evaluations": [],
        "call": call_block,
        "failure": failure,
    }
    body["digest"] = canonical_digest(body)
    return body


def _fetch_live_snapshot(
    auth_client: Any, test_execution_id: uuid.UUID | str
) -> dict[str, Any]:
    response = auth_client.get(_live_snapshot_url(test_execution_id))
    assert response.status_code == status.HTTP_200_OK, response.content
    snapshot: dict[str, Any] = response.json()
    _assert_snapshot_contract_and_invariants(snapshot)
    return snapshot


def _fetch_all_live_events(
    auth_client: Any,
    test_execution_id: uuid.UUID | str,
    *,
    scenario_key: str | None = None,
) -> list[dict[str, Any]]:
    collected: list[dict[str, Any]] = []
    cursor = ""
    while True:
        params: dict[str, Any] = {"limit": 100}
        if cursor:
            params["after"] = cursor
        if scenario_key is not None:
            params["scenario_key"] = scenario_key
        response = auth_client.get(_live_events_url(test_execution_id), params)
        assert response.status_code == status.HTTP_200_OK, response.content
        page = response.json()
        serializer = LiveRunEventsResponseSerializer(data=page)
        assert serializer.is_valid(), serializer.errors
        collected.extend(page["events"])
        if not page["has_more"]:
            break
        cursor = page["cursor"]
    seqs = [event["seq"] for event in collected]
    assert seqs == sorted(seqs)
    assert len(seqs) == len(set(seqs))
    return collected


def _assert_snapshot_contract_and_invariants(snapshot: dict[str, Any]) -> None:
    serializer = LiveRunSnapshotSerializer(data=snapshot)
    assert serializer.is_valid(), serializer.errors

    counts = snapshot["run"]["counts"]
    trials = snapshot["trials"]
    assert counts["done"] == counts["passed"] + counts["failed"] + counts["not_scored"]
    assert counts["total"] == (
        counts["queued"]
        + counts["running"]
        + counts["grading"]
        + counts["done"]
        + counts["interrupted"]
        + counts["not_started"]
    )
    assert counts["total"] == len(trials)
    for trial in trials:
        if trial["state"] == LiveTrialState.DONE.value:
            assert trial["verdict"] in {
                LiveTrialVerdict.PASSED.value,
                LiveTrialVerdict.FAILED.value,
                LiveTrialVerdict.UNMEASURED.value,
            }
        else:
            assert trial["verdict"] is None


def _assert_no_secrets_present(
    payload: Any, secrets_to_forbid: tuple[str, ...]
) -> None:
    serialized = json.dumps(payload, sort_keys=True)
    for secret in secrets_to_forbid:
        assert secret not in serialized, f"forbidden secret leaked: {secret!r}"


def _assert_no_secrets_in_text(
    raw_text: str, secrets_to_forbid: tuple[str, ...]
) -> None:
    for secret in secrets_to_forbid:
        assert secret not in raw_text, (
            f"forbidden secret leaked in response: {secret!r}"
        )


def _assert_no_secrets_in_logs(
    caplog: pytest.LogCaptureFixture, secrets_to_forbid: tuple[str, ...]
) -> None:
    captured_lines: list[str] = []
    for record in caplog.records:
        captured_lines.append(record.getMessage())
        captured_lines.append(str(record.msg))
        if record.args:
            captured_lines.append(repr(record.args))
    combined = "\n".join(captured_lines)
    for secret in secrets_to_forbid:
        assert secret not in combined, f"forbidden secret leaked in logs: {secret!r}"


def _fetch_live_trial_detail(
    client: Any,
    test_execution_id: uuid.UUID | str,
    call_execution_id: uuid.UUID | str,
) -> tuple[Any, dict[str, Any]]:
    response = client.get(_live_trial_url(test_execution_id, call_execution_id))
    assert response.status_code == status.HTTP_200_OK, response.content
    assert response["Cache-Control"] == "no-store"
    payload: dict[str, Any] = response.json()
    serializer = LiveTrialEvidenceResponseSerializer(data=payload)
    assert serializer.is_valid(), serializer.errors
    return response, payload


def _build_authoritative_transcript_bytes(
    *,
    caller_text: str,
    agent_text: str,
    base_ts: float,
) -> bytes:
    return json.dumps(
        {
            "messages": [
                {
                    "role": "user",
                    "content": caller_text,
                    "started_speaking_at": base_ts,
                    "stopped_speaking_at": base_ts + 2.4,
                },
                {
                    "role": "assistant",
                    "content": agent_text,
                    "started_speaking_at": base_ts + 2.7,
                    "stopped_speaking_at": base_ts + 5.9,
                },
            ]
        }
    ).encode("utf-8")


def _upload_transcript_artifact_http(
    guest_client: APIClient,
    *,
    capability: AttemptCapability,
    scenario_key: str,
    transcript_bytes: bytes,
) -> str:
    sha256_hex = hashlib.sha256(transcript_bytes).hexdigest()
    upload_client = APIClient()
    upload_client.credentials(
        HTTP_AUTHORIZATION=f"Bearer {capability.token}",
        HTTP_X_HARNESS_FENCE=capability.fence,
        HTTP_X_ARTIFACT_SIZE=str(len(transcript_bytes)),
        HTTP_X_ARTIFACT_KIND="transcript",
        HTTP_X_SCENARIO_KEY=scenario_key,
    )
    del guest_client
    response = upload_client.put(
        _attempt_artifact_url(capability.attempt.id, sha256_hex),
        data=transcript_bytes,
        content_type="application/json",
    )
    assert response.status_code in {
        status.HTTP_200_OK,
        status.HTTP_201_CREATED,
    }, response.content
    body: dict[str, Any] = response.json()
    assert body["artifact_id"] == f"sha256:{sha256_hex}"
    return str(body["artifact_id"])


def _create_cross_org_client() -> WorkspaceAwareAPIClient:
    suffix = uuid.uuid4().hex[:10]
    other_org = Organization.objects.create(name=f"Cross-org Contract Tenant {suffix}")
    other_user = User.objects.create_user(
        email=f"cross-org-{suffix}@futureagi.com",
        password="synthetic-cross-org-password",
        name="Cross Org Member",
        organization=other_org,
        organization_role="Owner",
    )
    OrganizationMembership.no_workspace_objects.create(
        user=other_user,
        organization=other_org,
        role="Owner",
        level=Level.OWNER,
        is_active=True,
    )
    other_workspace = Workspace.no_workspace_objects.create(
        name=f"Cross Org Workspace {suffix}",
        organization=other_org,
        created_by=other_user,
        is_active=True,
        is_default=True,
    )
    client = WorkspaceAwareAPIClient()
    client.force_authenticate(user=other_user)
    client.set_workspace(other_workspace)
    return client


def _assert_active_monitor_access_control(
    *,
    auth_client: Any,
    cross_org_client: Any,
    test_execution_id: uuid.UUID | str,
    call_execution_id: uuid.UUID | str,
    expected_mode: str,
    expected_provider: str,
    expected_vapi_url: str | None = None,
    expected_livekit_url: str | None = None,
    expected_livekit_room: str | None = None,
    expected_livekit_key: str | None = None,
    expected_livekit_secret: str | None = None,
    forbidden_secrets: tuple[str, ...],
) -> tuple[dict[str, Any], str | None]:
    _, member_payload = _fetch_live_trial_detail(
        auth_client, test_execution_id, call_execution_id
    )
    listen = member_payload["listen"]
    assert listen["available"] is True, listen
    assert listen["mode"] == expected_mode, listen
    assert listen["provider"] == expected_provider, listen
    assert listen["reason"] is None, listen

    minted_token: str | None = None
    if expected_mode == LiveListenMode.VAPI_WS.value:
        assert listen["url"] == expected_vapi_url
        assert listen["livekit_url"] is None
        assert listen["livekit_token"] is None
    else:
        assert listen["url"] is None
        assert listen["livekit_url"] == expected_livekit_url
        token = listen["livekit_token"]
        assert isinstance(token, str) and token
        assert expected_livekit_secret is not None
        decoded = jwt.decode(token, expected_livekit_secret, algorithms=["HS256"])
        assert decoded["iss"] == expected_livekit_key
        assert decoded["video"]["room"] == expected_livekit_room
        assert decoded["video"]["roomJoin"] is True
        assert decoded["video"]["canSubscribe"] is True
        assert decoded["video"]["canPublish"] is False
        assert decoded["video"]["canPublishData"] is False
        assert decoded["video"]["hidden"] is True
        assert decoded["exp"] - decoded["nbf"] <= LIVEKIT_VIEWER_TOKEN_MAX_TTL_SECONDS
        minted_token = token

    denial_secrets = (
        (*forbidden_secrets, minted_token)
        if minted_token is not None
        else forbidden_secrets
    )
    trial_url = _live_trial_url(test_execution_id, call_execution_id)

    cross_org_response = cross_org_client.get(trial_url)
    assert cross_org_response.status_code in {
        status.HTTP_403_FORBIDDEN,
        status.HTTP_404_NOT_FOUND,
    }, cross_org_response.status_code
    cross_org_text = cross_org_response.content.decode("utf-8", errors="replace")
    _assert_no_secrets_in_text(cross_org_text, denial_secrets)
    assert "livekit_token" not in cross_org_text
    assert "listen_url" not in cross_org_text

    anon_client = APIClient()
    anon_response = anon_client.get(trial_url)
    assert anon_response.status_code == status.HTTP_401_UNAUTHORIZED, (
        anon_response.status_code
    )
    anon_text = anon_response.content.decode("utf-8", errors="replace")
    _assert_no_secrets_in_text(anon_text, denial_secrets)
    assert "livekit_token" not in anon_text
    assert "listen_url" not in anon_text

    return member_payload, minted_token


def _assert_public_share_zero_leaks(
    *,
    auth_client: Any,
    test_execution_id: uuid.UUID | str,
    forbidden_secrets: tuple[str, ...],
) -> dict[str, Any]:
    create_response = auth_client.post(
        _run_share_url(test_execution_id),
        {"expires_in_days": 7},
        format="json",
    )
    assert create_response.status_code == status.HTTP_201_CREATED, (
        create_response.content
    )
    token = str(create_response.json()["token"])
    assert len(token) >= 32

    public_response = APIClient().get(_shared_run_report_url(token))
    assert public_response.status_code == status.HTTP_200_OK, public_response.content
    assert public_response["Cache-Control"] == "no-store"
    report: dict[str, Any] = public_response.json()
    serializer = SharedRunReportResponseSerializer(data=report)
    assert serializer.is_valid(), serializer.errors
    _assert_no_secrets_present(report, forbidden_secrets)
    serialized = json.dumps(report, sort_keys=True)
    for forbidden_key in (
        "listen_url",
        "livekit_token",
        "LIVEKIT_API_KEY",
        "LIVEKIT_API_SECRET",
    ):
        assert forbidden_key not in serialized
    return report


async def _run_sync_db(fn: Callable[[], Any]) -> Any:
    def _wrapped() -> Any:
        close_old_connections()
        try:
            return fn()
        finally:
            connections.close_all()

    return await asyncio.to_thread(_wrapped)


async def _connect_live_run_socket(
    *,
    user: Any,
    organization: Any,
    workspace: Any,
    test_execution_id: uuid.UUID | str,
) -> WebsocketCommunicator:
    access_token: str = await _run_sync_db(lambda: str(issue_tokens(user)["access"]))
    path = (
        f"/ws/simulate/runs/{test_execution_id}/"
        f"?organization_id={organization.id}"
        f"&workspace_id={workspace.id}"
    )
    socket = WebsocketCommunicator(
        _LIVE_RUN_WS_APPLICATION,
        path,
        subprotocols=["fi.auth.v1", f"bearer.{quote(access_token, safe='')}"],
    )
    connected, close_code = await socket.connect(timeout=10)
    assert connected is True, f"LiveRunConsumer refused connection: {close_code}"
    return socket


async def _drain_live_socket_frames(
    socket: WebsocketCommunicator,
    *,
    settle_timeout: float = 0.2,
) -> list[dict[str, Any]]:
    frames: list[dict[str, Any]] = []
    while not await socket.receive_nothing(timeout=settle_timeout):
        message = await socket.receive_output(timeout=5)
        if message["type"] != "websocket.send":
            continue
        frame: dict[str, Any] = json.loads(message["text"])
        if frame.get("type") == LiveWsFrameType.EVENT.value:
            event_serializer = LiveWsEventFrameSerializer(data=frame)
            assert event_serializer.is_valid(), event_serializer.errors
        elif frame.get("type") == LiveWsFrameType.RESYNC.value:
            resync_serializer = LiveWsResyncFrameSerializer(data=frame)
            assert resync_serializer.is_valid(), resync_serializer.errors
        frames.append(frame)
    return frames


def _assert_ws_seq_parity(
    ws_frames: list[dict[str, Any]],
    live_events: list[dict[str, Any]],
    *,
    require_full_history: bool,
) -> list[dict[str, Any]]:
    ws_event_frames = [
        frame for frame in ws_frames if frame["type"] == LiveWsFrameType.EVENT.value
    ]
    assert ws_event_frames, "expected LiveRunConsumer to deliver event frames"
    ws_seqs = [int(frame["seq"]) for frame in ws_event_frames]
    assert ws_seqs == sorted(ws_seqs)
    assert len(ws_seqs) == len(set(ws_seqs))

    if require_full_history:
        expected_events = live_events
    else:
        first_ws_seq = ws_seqs[0]
        expected_events = [
            event for event in live_events if int(event["seq"]) >= first_ws_seq
        ]
    assert ws_seqs == [int(event["seq"]) for event in expected_events]
    assert [frame["event"]["type"] for frame in ws_event_frames] == [
        event["type"] for event in expected_events
    ]
    return ws_event_frames


class _DeterministicPauseClock:
    """Virtual monotonic clock + async sleep gate for deterministic T24 tests."""

    def __init__(self, start: float = 1000.0) -> None:
        self._current = start
        self.requested_sleeps: list[float] = []
        self.sleep_entered = asyncio.Event()
        self._advanced = asyncio.Event()

    def now(self) -> float:
        return self._current

    async def sleep(self, duration: float) -> None:
        self.requested_sleeps.append(float(duration))
        target = self._current + float(duration)
        self.sleep_entered.set()
        while self._current < target:
            self._advanced.clear()
            await self._advanced.wait()

    def advance(self, seconds: float) -> None:
        self._current += float(seconds)
        self._advanced.set()


# =============================================================================
# Part A: Self-contained CI Contract Tests (no ALK checkout required)
# =============================================================================


def test_ci_contract_all_v14_events_projected_and_counts_invariants(
    organization: Any,
    workspace: Any,
    user: Any,
    auth_client: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenario_keys = ("refund-handoff__t1", "rate-limit-trial__t1")
    job, capability, execution, scenario_ids = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        scenario_keys=scenario_keys,
    )
    cross_org_client = _create_cross_org_client()
    guest_client = _guest_client(capability)
    storage = _InMemoryStorageClient()
    now = timezone.now()
    sequence = 0

    def post_events(
        items: list[tuple[str, str, dict[str, Any], datetime]],
    ) -> dict[str, Any]:
        nonlocal sequence
        wire_events = []
        for stage, event_type, payload, emitted_at in items:
            sequence += 1
            wire_events.append(
                _build_wire_event(
                    job=job,
                    attempt=capability.attempt,
                    sequence=sequence,
                    stage=stage,
                    event_type=event_type,
                    payload=payload,
                    emitted_at=emitted_at,
                )
            )
        response = guest_client.post(
            _attempt_events_url(capability.attempt.id),
            data=json.dumps(
                {"schema_version": _EVENT_SCHEMA_VERSION, "events": wire_events}
            ).encode("utf-8"),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        body: dict[str, Any] = response.json()
        assert body["rejected"] == [], body["rejected"]
        assert body["acked_through_sequence"] == sequence
        return body

    forbidden_secrets = (_SECRET_VAPI_LISTEN_URL, _SECRET_VAPI_TOKEN)

    def _run_sync_steps() -> tuple[dict[str, Any], list[dict[str, Any]]]:
        HostedHarnessAttempt.no_workspace_objects.filter(
            id=capability.attempt.id
        ).update(heartbeat_at=now + timedelta(seconds=15))
        initial_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert initial_snapshot["run"]["last_event_at"] is None
        assert initial_snapshot["run"]["counts"]["queued"] == 2
        trial_one_call_id = next(
            trial["call_execution_id"]
            for trial in initial_snapshot["trials"]
            if trial["scenario_key"] == scenario_keys[0]
        )

        monitor_expires_at = _format_rfc3339_millis(now + timedelta(minutes=10))
        post_events(
            [
                (
                    "running",
                    LiveViewEventType.STAGE_CHANGED.value,
                    {"from": "provisioning", "to": "running"},
                    now,
                ),
                (
                    "running",
                    AlkV14EventType.HEARTBEAT.value,
                    {"active": [scenario_keys[0]], "queued": 1},
                    now + timedelta(seconds=1),
                ),
                (
                    "running",
                    LiveViewEventType.SCENARIO_STARTED.value,
                    {
                        "scenario_key": scenario_keys[0],
                        "world_index": 0,
                        "scenario_attempt": 1,
                    },
                    now + timedelta(seconds=2),
                ),
                (
                    "running",
                    LiveViewEventType.CALL_CONNECTED.value,
                    {
                        "scenario_key": scenario_keys[0],
                        "provider_call_id": "vapi-call-ci-1",
                    },
                    now + timedelta(seconds=3),
                ),
                (
                    "running",
                    AlkV14EventType.CALL_MONITOR.value,
                    {
                        "scenario_key": scenario_keys[0],
                        "provider": CallMonitorProvider.VAPI.value,
                        "listen_url": _SECRET_VAPI_LISTEN_URL,
                        "expires_at": monitor_expires_at,
                    },
                    now + timedelta(seconds=4),
                ),
            ]
        )

        active_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        first_guest_event_at = active_snapshot["run"]["last_event_at"]
        assert first_guest_event_at is not None
        HostedHarnessAttempt.no_workspace_objects.filter(
            id=capability.attempt.id
        ).update(heartbeat_at=now + timedelta(minutes=2))
        poll_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert poll_snapshot["run"]["last_event_at"] == first_guest_event_at

        stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
            attempt=capability.attempt,
            event_type=AlkV14EventType.CALL_MONITOR.value,
        )
        assert stored_monitor.payload == {
            "scenario_key": scenario_keys[0],
            "provider": CallMonitorProvider.VAPI.value,
            "expires_at": monitor_expires_at,
            "redacted": True,
        }
        cached_vapi = get_listen_monitor(
            execution_id=execution.id, scenario_key=scenario_keys[0]
        )
        assert cached_vapi is not None
        assert cached_vapi["listen_url"] == _SECRET_VAPI_LISTEN_URL
        assert active_snapshot["run"]["listen_live"] == {
            "available": True,
            "reason": None,
        }
        _assert_no_secrets_present(active_snapshot, forbidden_secrets)

        _assert_active_monitor_access_control(
            auth_client=auth_client,
            cross_org_client=cross_org_client,
            test_execution_id=execution.id,
            call_execution_id=trial_one_call_id,
            expected_mode=LiveListenMode.VAPI_WS.value,
            expected_provider=CallMonitorProvider.VAPI.value,
            expected_vapi_url=_SECRET_VAPI_LISTEN_URL,
            forbidden_secrets=forbidden_secrets,
        )

        bounded_text = "x" * 3988 + "…[truncated]"
        boundary_turn_payload: dict[str, Any] = {
            "scenario_key": scenario_keys[0],
            "turn": 3,
            "role": LiveTurnRole.SYSTEM.value,
            "participant": "truncation-boundary",
            "start_ms": 2200,
            "end_ms": 2400,
            "text": bounded_text,
            "truncated": True,
            "interrupted": False,
            "tool_calls": [
                {
                    "id": f"mcp-call-{index}",
                    "name": "mcp.world_records.query",
                    "status": LiveToolCallStatus.OK.value,
                    "latency_ms": 15,
                    "args_preview": "a" * 480,
                    "result_preview": "r" * 480,
                }
                for index in range(12)
            ],
            "handoff": None,
        }
        assert (
            len(canonical_json_bytes(boundary_turn_payload)) <= _EVENT_PAYLOAD_MAX_BYTES
        )

        post_events(
            [
                (
                    "running",
                    AlkV14EventType.SCENARIO_TURN.value,
                    {
                        "scenario_key": scenario_keys[0],
                        "turn": 0,
                        "role": LiveTurnRole.CALLER.value,
                        "participant": "caller",
                        "start_ms": 0,
                        "end_ms": 400,
                        "text": "I was charged twice on invoice 441.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    },
                    now + timedelta(seconds=5),
                ),
                (
                    "running",
                    AlkV14EventType.SCENARIO_TURN.value,
                    {
                        "scenario_key": scenario_keys[0],
                        "turn": 1,
                        "role": LiveTurnRole.AGENT.value,
                        "participant": "triage-agent",
                        "start_ms": 450,
                        "end_ms": 1100,
                        "text": "Checking invoice 441 and transferring to billing.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [
                            {
                                "id": "tc-1",
                                "name": "lookup_invoice",
                                "status": LiveToolCallStatus.PENDING.value,
                                "latency_ms": None,
                                "args_preview": '{"invoice_id":"441"}',
                                "result_preview": "",
                            },
                            {
                                "id": "tc-1-done",
                                "name": "lookup_invoice",
                                "status": LiveToolCallStatus.OK.value,
                                "latency_ms": 42,
                                "args_preview": '{"invoice_id":"441"}',
                                "result_preview": '{"duplicate":true}',
                            },
                            {
                                "id": "tc-2-err",
                                "name": "verify_promo_code",
                                "status": LiveToolCallStatus.ERROR.value,
                                "latency_ms": 19,
                                "args_preview": '{"code":"EXPIRED"}',
                                "result_preview": '{"error":"expired"}',
                            },
                        ],
                        "handoff": {"from": "triage-agent", "to": "billing-worker"},
                    },
                    now + timedelta(seconds=6),
                ),
                (
                    "running",
                    AlkV14EventType.SCENARIO_TURN.value,
                    {
                        "scenario_key": scenario_keys[0],
                        "turn": 2,
                        "role": LiveTurnRole.WORKER.value,
                        "participant": "billing-worker",
                        "start_ms": 1200,
                        "end_ms": 1900,
                        "text": "Refund issued for duplicate invoice 441.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [
                            {
                                "id": "mcp-refund-1",
                                "name": "mcp.billing.issue_refund",
                                "status": LiveToolCallStatus.OK.value,
                                "latency_ms": 68,
                                "args_preview": '{"invoice_id":"441"}',
                                "result_preview": '{"refund_id":"rf_99"}',
                            }
                        ],
                        "handoff": None,
                    },
                    now + timedelta(seconds=7),
                ),
                (
                    "running",
                    AlkV14EventType.SCENARIO_TURN.value,
                    boundary_turn_payload,
                    now + timedelta(seconds=8),
                ),
            ]
        )

        turns_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert turns_snapshot["run"]["agent"]["multi_agent"] is True
        trial_one = next(
            trial
            for trial in turns_snapshot["trials"]
            if trial["scenario_key"] == scenario_keys[0]
        )
        assert trial_one["state"] == LiveTrialState.RUNNING.value
        assert trial_one["turn_count"] == 4

        _, pre_receipt_trial = _fetch_live_trial_detail(
            auth_client, execution.id, trial_one_call_id
        )
        assert pre_receipt_trial["final"] is False
        assert [turn["text"] for turn in pre_receipt_trial["turns"][:3]] == [
            "I was charged twice on invoice 441.",
            "Checking invoice 441 and transferring to billing.",
            "Refund issued for duplicate invoice 441.",
        ]

        post_events(
            [
                (
                    "running",
                    AlkV14EventType.PROVIDER_PAUSED.value,
                    {
                        "provider": "vapi",
                        "status_code": 429,
                        "retry_after_s": 20,
                        "queued": 1,
                    },
                    now + timedelta(seconds=9),
                )
            ]
        )
        paused_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert paused_snapshot["run"]["pause"] is not None
        assert paused_snapshot["run"]["pause"]["provider"] == "vapi"
        assert paused_snapshot["run"]["pause"]["status_code"] == 429
        assert paused_snapshot["run"]["pause"]["retry_after_s"] == 20
        assert paused_snapshot["run"]["counts"]["failed"] == 0
        assert paused_snapshot["run"]["counts"]["queued"] == 1

        post_events(
            [
                (
                    "running",
                    AlkV14EventType.PROVIDER_RESUMED.value,
                    {"provider": "vapi"},
                    now + timedelta(seconds=10),
                )
            ]
        )
        resumed_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert resumed_snapshot["run"]["pause"] is None

        post_events(
            [
                (
                    "running",
                    AlkV14EventType.SCENARIO_GRADING.value,
                    {"scenario_key": scenario_keys[0]},
                    now + timedelta(seconds=11),
                )
            ]
        )
        grading_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        grading_trial = next(
            trial
            for trial in grading_snapshot["trials"]
            if trial["scenario_key"] == scenario_keys[0]
        )
        assert grading_trial["state"] == LiveTrialState.GRADING.value
        assert grading_snapshot["run"]["counts"]["grading"] == 1
        assert (
            get_listen_monitor(execution_id=execution.id, scenario_key=scenario_keys[0])
            is None
        )

        transcript_bytes = _build_authoritative_transcript_bytes(
            caller_text=_CI_RECEIPT_CALLER_TEXT,
            agent_text=_CI_RECEIPT_AGENT_TEXT,
            base_ts=now.timestamp(),
        )
        transcript_artifact_id = _upload_transcript_artifact_http(
            guest_client,
            capability=capability,
            scenario_key=scenario_keys[0],
            transcript_bytes=transcript_bytes,
        )
        receipt_one = _build_wire_receipt(
            job=job,
            attempt=capability.attempt,
            scenario_key=scenario_keys[0],
            scenario_id=scenario_ids[scenario_keys[0]],
            status_value="passed",
            turns=7,
            started_at=now + timedelta(seconds=2),
            ended_at=now + timedelta(seconds=12),
            transcript_artifact=transcript_artifact_id,
        )
        receipt_one_response = guest_client.post(
            _attempt_results_url(capability.attempt.id),
            data=json.dumps(receipt_one).encode("utf-8"),
            content_type="application/json",
        )
        assert receipt_one_response.status_code == status.HTTP_200_OK, (
            receipt_one_response.content
        )
        assert receipt_one_response.json() == {"accepted": True, "duplicate": False}

        _, post_receipt_trial = _fetch_live_trial_detail(
            auth_client, execution.id, trial_one_call_id
        )
        assert post_receipt_trial["final"] is True
        assert [turn["text"] for turn in post_receipt_trial["turns"]] == [
            _CI_RECEIPT_CALLER_TEXT,
            _CI_RECEIPT_AGENT_TEXT,
        ]
        assert post_receipt_trial["turns"][0]["role"] == LiveTurnRole.CALLER.value
        assert post_receipt_trial["turns"][1]["role"] == LiveTurnRole.AGENT.value

        # T2: late scenario_turn after receipt must never override authoritative transcript or terminal state.
        post_events(
            [
                (
                    "running",
                    AlkV14EventType.SCENARIO_TURN.value,
                    {
                        "scenario_key": scenario_keys[0],
                        "turn": 99,
                        "role": LiveTurnRole.CALLER.value,
                        "participant": "caller",
                        "start_ms": 9900,
                        "end_ms": 9950,
                        "text": _LATE_LIVE_TURN_TEXT,
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    },
                    now + timedelta(seconds=13),
                )
            ]
        )
        _, post_late_turn_trial = _fetch_live_trial_detail(
            auth_client, execution.id, trial_one_call_id
        )
        assert post_late_turn_trial["final"] is True
        assert [turn["text"] for turn in post_late_turn_trial["turns"]] == [
            _CI_RECEIPT_CALLER_TEXT,
            _CI_RECEIPT_AGENT_TEXT,
        ]
        assert _LATE_LIVE_TURN_TEXT not in json.dumps(post_late_turn_trial)
        post_late_turn_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        post_late_trial_row = next(
            trial
            for trial in post_late_turn_snapshot["trials"]
            if trial["scenario_key"] == scenario_keys[0]
        )
        assert post_late_trial_row["state"] == LiveTrialState.DONE.value
        assert post_late_trial_row["verdict"] == LiveTrialVerdict.PASSED.value
        assert post_late_trial_row["turn_count"] == 7

        receipt_two = _build_wire_receipt(
            job=job,
            attempt=capability.attempt,
            scenario_key=scenario_keys[1],
            scenario_id=scenario_ids[scenario_keys[1]],
            status_value="errored",
            turns=None,
            started_at=now + timedelta(seconds=14),
            ended_at=now + timedelta(seconds=15),
            failure={
                "domain": PROVIDER_RATE_LIMITED_DOMAIN,
                "stage": "running",
                "code": PROVIDER_RATE_LIMITED_CODE,
                "message": "Vapi returned HTTP 429 after retry budget exhausted",
            },
        )
        receipt_two_response = guest_client.post(
            _attempt_results_url(capability.attempt.id),
            data=json.dumps(receipt_two).encode("utf-8"),
            content_type="application/json",
        )
        assert receipt_two_response.status_code == status.HTTP_200_OK, (
            receipt_two_response.content
        )

        post_events(
            [
                (
                    "completed",
                    LiveViewEventType.TERMINAL.value,
                    {
                        "stage": "completed",
                        "reason": None,
                        "failure": None,
                        "scenario_counts": {
                            "passed": 1,
                            "failed": 0,
                            "errored": 1,
                            "skipped": 0,
                        },
                    },
                    now + timedelta(seconds=16),
                )
            ]
        )
        record_cleanup(
            capability.attempt.id,
            provider_ref="contract-sandbox-ci",
            verified_absent=True,
        )

        final_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert final_snapshot["run"]["status"] == LiveRunStatus.COMPLETED.value
        final_trials = {
            trial["scenario_key"]: trial for trial in final_snapshot["trials"]
        }
        assert final_trials[scenario_keys[0]]["state"] == LiveTrialState.DONE.value
        assert (
            final_trials[scenario_keys[0]]["verdict"] == LiveTrialVerdict.PASSED.value
        )
        assert final_trials[scenario_keys[0]]["turn_count"] == 7
        assert (
            final_trials[scenario_keys[1]]["state"] == LiveTrialState.INTERRUPTED.value
        )
        assert final_trials[scenario_keys[1]]["verdict"] is None
        assert final_snapshot["run"]["counts"] == {
            "total": 2,
            "queued": 0,
            "running": 0,
            "grading": 0,
            "done": 1,
            "passed": 1,
            "failed": 0,
            "not_scored": 0,
            "interrupted": 1,
            "not_started": 0,
        }
        assert cache.get(listen_url_cache_key(execution.id, scenario_keys[0])) is None

        live_events = _fetch_all_live_events(auth_client, execution.id)
        projected_types = {event["type"] for event in live_events}
        expected_v14_types = set(AlkV14EventType.values)
        assert expected_v14_types <= projected_types
        assert {
            LiveViewEventType.STAGE_CHANGED.value,
            LiveViewEventType.SCENARIO_STARTED.value,
            LiveViewEventType.CALL_CONNECTED.value,
            LiveViewEventType.TERMINAL.value,
        } <= projected_types
        projected_turns = [
            event["payload"]
            for event in live_events
            if event["type"] == AlkV14EventType.SCENARIO_TURN.value
        ]
        assert len(projected_turns) == 5
        assert projected_turns[1]["handoff"] == {
            "from": "triage-agent",
            "to": "billing-worker",
        }
        assert {call["status"] for call in projected_turns[1]["tool_calls"]} == {
            LiveToolCallStatus.PENDING.value,
            LiveToolCallStatus.OK.value,
            LiveToolCallStatus.ERROR.value,
        }
        assert projected_turns[2]["tool_calls"][0]["name"] == "mcp.billing.issue_refund"
        assert projected_turns[3]["truncated"] is True
        _assert_no_secrets_present(live_events, forbidden_secrets)

        _assert_public_share_zero_leaks(
            auth_client=auth_client,
            test_execution_id=execution.id,
            forbidden_secrets=forbidden_secrets,
        )
        return final_snapshot, live_events

    async def _run_with_live_socket() -> tuple[
        dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]
    ]:
        socket = await _connect_live_run_socket(
            user=user,
            organization=organization,
            workspace=workspace,
            test_execution_id=execution.id,
        )
        try:
            final_snapshot, live_events = await _run_sync_db(_run_sync_steps)
            ws_frames = await _drain_live_socket_frames(socket)
            return final_snapshot, live_events, ws_frames
        finally:
            await socket.disconnect()

    caplog.clear()
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
    ):
        _, live_events, ws_frames = asyncio.run(_run_with_live_socket())

    ws_event_frames = _assert_ws_seq_parity(
        ws_frames, live_events, require_full_history=True
    )
    ws_resync_frames = [
        frame for frame in ws_frames if frame["type"] == LiveWsFrameType.RESYNC.value
    ]
    assert len(ws_resync_frames) == 2
    assert set(AlkV14EventType.values) <= {
        frame["event"]["type"] for frame in ws_event_frames
    }
    _assert_no_secrets_present(ws_frames, forbidden_secrets)
    _assert_no_secrets_in_logs(caplog, forbidden_secrets)


def test_ci_contract_livekit_call_monitor_redacted_and_projected(
    organization: Any,
    workspace: Any,
    user: Any,
    auth_client: Any,
    caplog: pytest.LogCaptureFixture,
) -> None:
    scenario_key = "livekit-voice-trial__t1"
    secret_refs = _create_livekit_secret_refs(
        organization, prefix=f"ci_{uuid.uuid4().hex[:8]}"
    )
    job, capability, execution, scenario_ids = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.LIVEKIT.value,
        scenario_keys=(scenario_key,),
        secret_refs=secret_refs,
    )
    cross_org_client = _create_cross_org_client()
    guest_client = _guest_client(capability)
    now = timezone.now()
    livekit_room_name = f"harness-{str(job.id)[:8]}-a{capability.attempt.attempt_number}-{scenario_key}-s1-contract"
    monitor_expires_at = _format_rfc3339_millis(now + timedelta(minutes=10))
    base_forbidden_secrets = (
        livekit_room_name,
        _LIVEKIT_ORIGIN_URL,
        _SECRET_LIVEKIT_API_KEY,
        _SECRET_LIVEKIT_API_SECRET,
    )

    def _run_sync_steps() -> tuple[list[dict[str, Any]], str]:
        initial_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        call_execution_id = initial_snapshot["trials"][0]["call_execution_id"]

        wire_events = [
            _build_wire_event(
                job=job,
                attempt=capability.attempt,
                sequence=1,
                stage="running",
                event_type=LiveViewEventType.SCENARIO_STARTED.value,
                payload={
                    "scenario_key": scenario_key,
                    "world_index": 0,
                    "scenario_attempt": 1,
                },
                emitted_at=now,
            ),
            _build_wire_event(
                job=job,
                attempt=capability.attempt,
                sequence=2,
                stage="running",
                event_type=LiveViewEventType.CALL_CONNECTED.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider_call_id": "lk-call-ci-1",
                },
                emitted_at=now + timedelta(seconds=1),
            ),
            _build_wire_event(
                job=job,
                attempt=capability.attempt,
                sequence=3,
                stage="running",
                event_type=AlkV14EventType.CALL_MONITOR.value,
                payload={
                    "scenario_key": scenario_key,
                    "provider": CallMonitorProvider.LIVEKIT.value,
                    "room_name": livekit_room_name,
                    "livekit_url": _LIVEKIT_TRAILING_SLASH_URL,
                    "expires_at": monitor_expires_at,
                },
                emitted_at=now + timedelta(seconds=2),
            ),
        ]
        response = guest_client.post(
            _attempt_events_url(capability.attempt.id),
            data=json.dumps(
                {"schema_version": _EVENT_SCHEMA_VERSION, "events": wire_events}
            ).encode("utf-8"),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        assert response.json() == {"acked_through_sequence": 3, "rejected": []}

        stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
            attempt=capability.attempt,
            event_type=AlkV14EventType.CALL_MONITOR.value,
        )
        assert stored_monitor.accepted is True
        assert stored_monitor.payload == {
            "scenario_key": scenario_key,
            "provider": CallMonitorProvider.LIVEKIT.value,
            "expires_at": monitor_expires_at,
            "redacted": True,
        }
        _assert_no_secrets_present(stored_monitor.payload, base_forbidden_secrets)

        cached_monitor = get_livekit_monitor(
            execution_id=execution.id, scenario_key=scenario_key
        )
        assert cached_monitor is not None
        assert cached_monitor["room_name"] == livekit_room_name
        assert cached_monitor["livekit_url"] == _LIVEKIT_ORIGIN_URL

        _, minted_token = _assert_active_monitor_access_control(
            auth_client=auth_client,
            cross_org_client=cross_org_client,
            test_execution_id=execution.id,
            call_execution_id=call_execution_id,
            expected_mode=LiveListenMode.LIVEKIT.value,
            expected_provider=CallMonitorProvider.LIVEKIT.value,
            expected_livekit_url=_LIVEKIT_ORIGIN_URL,
            expected_livekit_room=livekit_room_name,
            expected_livekit_key=_SECRET_LIVEKIT_API_KEY,
            expected_livekit_secret=_SECRET_LIVEKIT_API_SECRET,
            forbidden_secrets=base_forbidden_secrets,
        )
        assert minted_token is not None
        all_forbidden = (*base_forbidden_secrets, minted_token)

        live_snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert live_snapshot["run"]["listen_live"] == {
            "available": True,
            "reason": None,
        }
        _assert_no_secrets_present(live_snapshot, all_forbidden)

        live_events = _fetch_all_live_events(auth_client, execution.id)
        monitor_events = [
            event
            for event in live_events
            if event["type"] == AlkV14EventType.CALL_MONITOR.value
        ]
        assert len(monitor_events) == 1
        assert monitor_events[0]["payload"] == {
            "scenario_key": scenario_key,
            "provider": CallMonitorProvider.LIVEKIT.value,
            "expires_at": monitor_expires_at,
            "redacted": True,
        }
        _assert_no_secrets_present(monitor_events[0], all_forbidden)

        receipt = _build_wire_receipt(
            job=job,
            attempt=capability.attempt,
            scenario_key=scenario_key,
            scenario_id=scenario_ids[scenario_key],
            status_value="passed",
            turns=3,
            started_at=now,
            ended_at=now + timedelta(seconds=10),
        )
        receipt_response = guest_client.post(
            _attempt_results_url(capability.attempt.id),
            data=json.dumps(receipt).encode("utf-8"),
            content_type="application/json",
        )
        assert receipt_response.status_code == status.HTTP_200_OK, (
            receipt_response.content
        )
        assert (
            get_livekit_monitor(execution_id=execution.id, scenario_key=scenario_key)
            is None
        )

        terminal_event = _build_wire_event(
            job=job,
            attempt=capability.attempt,
            sequence=4,
            stage="completed",
            event_type=LiveViewEventType.TERMINAL.value,
            payload={
                "stage": "completed",
                "reason": None,
                "failure": None,
                "scenario_counts": {
                    "passed": 1,
                    "failed": 0,
                    "errored": 0,
                    "skipped": 0,
                },
            },
            emitted_at=now + timedelta(seconds=11),
        )
        terminal_response = guest_client.post(
            _attempt_events_url(capability.attempt.id),
            data=json.dumps(
                {
                    "schema_version": _EVENT_SCHEMA_VERSION,
                    "events": [terminal_event],
                }
            ).encode("utf-8"),
            content_type="application/json",
        )
        assert terminal_response.status_code == status.HTTP_200_OK, (
            terminal_response.content
        )
        assert terminal_response.json() == {"acked_through_sequence": 4, "rejected": []}
        record_cleanup(
            capability.attempt.id,
            provider_ref="contract-sandbox-ci-livekit",
            verified_absent=True,
        )

        final_events = _fetch_all_live_events(auth_client, execution.id)
        _assert_no_secrets_present(final_events, all_forbidden)
        _assert_public_share_zero_leaks(
            auth_client=auth_client,
            test_execution_id=execution.id,
            forbidden_secrets=all_forbidden,
        )
        return final_events, minted_token

    async def _run_with_live_socket() -> tuple[
        list[dict[str, Any]], str, list[dict[str, Any]]
    ]:
        socket = await _connect_live_run_socket(
            user=user,
            organization=organization,
            workspace=workspace,
            test_execution_id=execution.id,
        )
        try:
            live_events, minted_token = await _run_sync_db(_run_sync_steps)
            ws_frames = await _drain_live_socket_frames(socket)
            return live_events, minted_token, ws_frames
        finally:
            await socket.disconnect()

    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        live_events, minted_token, ws_frames = asyncio.run(_run_with_live_socket())

    all_forbidden = (*base_forbidden_secrets, minted_token)
    ws_event_frames = _assert_ws_seq_parity(
        ws_frames, live_events, require_full_history=True
    )
    ws_monitor_frames = [
        frame
        for frame in ws_event_frames
        if frame["event"]["type"] == AlkV14EventType.CALL_MONITOR.value
    ]
    assert len(ws_monitor_frames) == 1
    _assert_no_secrets_present(ws_frames, all_forbidden)
    _assert_no_secrets_in_logs(
        caplog,
        (
            livekit_room_name,
            _SECRET_LIVEKIT_API_KEY,
            _SECRET_LIVEKIT_API_SECRET,
            minted_token,
        ),
    )


def test_ci_contract_unknown_future_event_type_rejected_per_event_t4(
    organization: Any,
    workspace: Any,
    user: Any,
    auth_client: Any,
) -> None:
    scenario_key = "future-event-compat__t1"
    job, capability, execution, _ = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        scenario_keys=(scenario_key,),
    )
    guest_client = _guest_client(capability)
    now = timezone.now()

    def _run_sync_steps() -> list[dict[str, Any]]:
        batch = [
            _build_wire_event(
                job=job,
                attempt=capability.attempt,
                sequence=1,
                stage="running",
                event_type=AlkV14EventType.HEARTBEAT.value,
                payload={"active": [scenario_key], "queued": 0},
                emitted_at=now,
            ),
            _build_wire_event(
                job=job,
                attempt=capability.attempt,
                sequence=2,
                stage="running",
                event_type="future_telemetry_v2",
                payload={"scenario_key": scenario_key, "metric": 99},
                emitted_at=now + timedelta(seconds=1),
            ),
            _build_wire_event(
                job=job,
                attempt=capability.attempt,
                sequence=3,
                stage="running",
                event_type=AlkV14EventType.SCENARIO_TURN.value,
                payload={
                    "scenario_key": scenario_key,
                    "turn": 0,
                    "role": LiveTurnRole.CALLER.value,
                    "participant": "caller",
                    "start_ms": 0,
                    "end_ms": 250,
                    "text": "Still running after unknown future event.",
                    "truncated": False,
                    "interrupted": False,
                    "tool_calls": [],
                    "handoff": None,
                },
                emitted_at=now + timedelta(seconds=2),
            ),
        ]
        response = guest_client.post(
            _attempt_events_url(capability.attempt.id),
            data=json.dumps(
                {"schema_version": _EVENT_SCHEMA_VERSION, "events": batch}
            ).encode("utf-8"),
            content_type="application/json",
        )
        assert response.status_code == status.HTTP_200_OK, response.content
        body = response.json()
        assert body["acked_through_sequence"] == 3
        assert len(body["rejected"]) == 1
        assert body["rejected"][0]["sequence"] == 2
        assert body["rejected"][0]["code"] == "event_type_unknown"

        snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
        assert snapshot["trials"][0]["state"] == LiveTrialState.RUNNING.value
        assert snapshot["trials"][0]["turn_count"] == 1

        live_events = _fetch_all_live_events(auth_client, execution.id)
        assert [event["type"] for event in live_events] == [
            AlkV14EventType.HEARTBEAT.value,
            AlkV14EventType.SCENARIO_TURN.value,
        ]
        return live_events

    async def _run_with_live_socket() -> tuple[
        list[dict[str, Any]], list[dict[str, Any]]
    ]:
        socket = await _connect_live_run_socket(
            user=user,
            organization=organization,
            workspace=workspace,
            test_execution_id=execution.id,
        )
        try:
            live_events = await _run_sync_db(_run_sync_steps)
            ws_frames = await _drain_live_socket_frames(socket)
            return live_events, ws_frames
        finally:
            await socket.disconnect()

    live_events, ws_frames = asyncio.run(_run_with_live_socket())
    ws_event_frames = _assert_ws_seq_parity(
        ws_frames, live_events, require_full_history=True
    )
    assert [frame["event"]["type"] for frame in ws_event_frames] == [
        AlkV14EventType.HEARTBEAT.value,
        AlkV14EventType.SCENARIO_TURN.value,
    ]


# =============================================================================
# Part B: Real ALK feat/live-view Contract Integration Tests (ALK_REPO_PATH)
# =============================================================================


@dataclass
class _RecordedHttpExchange:
    method: str
    path: str
    status_code: int
    response_body: Any


class _DjangoPlatformTransport:
    """Forwards real ALK outbound HTTP requests directly to Django views."""

    def __init__(
        self,
        *,
        outbound_module: Any,
        on_after_events: Callable[[list[dict[str, Any]], dict[str, Any]], None]
        | None = None,
        on_after_results: Callable[[dict[str, Any], dict[str, Any]], None]
        | None = None,
    ) -> None:
        self._outbound = outbound_module
        self._on_after_events = on_after_events
        self._on_after_results = on_after_results
        self._lock = threading.Lock()
        self.exchanges: list[_RecordedHttpExchange] = []
        self.sent_events: list[dict[str, Any]] = []
        self.rejected_events: list[dict[str, Any]] = []

    def request(
        self,
        method: str,
        url: str,
        *,
        headers: dict[str, str],
        json_body: dict[str, Any] | None = None,
        data: bytes | Any | None = None,
        timeout: float = 30.0,
    ) -> Any:
        del timeout
        parsed = urlsplit(url)
        path = parsed.path
        if parsed.query:
            path = f"{path}?{parsed.query}"

        content_type = "application/json"
        wsgi_headers: dict[str, str] = {}
        for header_name, header_value in headers.items():
            if header_name.lower() == "content-type":
                content_type = header_value
            else:
                normalized_key = header_name.upper().replace("-", "_")
                wsgi_headers[f"HTTP_{normalized_key}"] = header_value

        if json_body is not None:
            raw_body = json.dumps(json_body).encode("utf-8")
        elif data is None:
            raw_body = b""
        elif isinstance(data, (bytes, bytearray)):
            raw_body = bytes(data)
        else:
            raw_body = b"".join(chunk for chunk in data)

        is_worker_thread = threading.current_thread() is not threading.main_thread()
        with self._lock:
            if is_worker_thread:
                close_old_connections()
            try:
                client = APIClient()
                client.credentials(**wsgi_headers)
                http_call = getattr(client, method.lower())
                django_response = http_call(
                    path,
                    data=raw_body,
                    content_type=content_type,
                )
                try:
                    parsed_body: Any = django_response.json()
                except ValueError:
                    parsed_body = django_response.content.decode(
                        "utf-8", errors="replace"
                    )
                response_headers = dict(django_response.items())
                self.exchanges.append(
                    _RecordedHttpExchange(
                        method=method.upper(),
                        path=path,
                        status_code=django_response.status_code,
                        response_body=parsed_body,
                    )
                )
                if path.endswith("/events/") and method.upper() == "POST":
                    decoded = json.loads(raw_body.decode("utf-8"))
                    batch_events = list(decoded.get("events", []))
                    self.sent_events.extend(batch_events)
                    if isinstance(parsed_body, dict):
                        self.rejected_events.extend(parsed_body.get("rejected", []))
                        if self._on_after_events is not None:
                            self._on_after_events(batch_events, parsed_body)
                elif (
                    path.endswith("/results/")
                    and method.upper() == "POST"
                    and isinstance(parsed_body, dict)
                    and self._on_after_results is not None
                ):
                    receipt_payload = json.loads(raw_body.decode("utf-8"))
                    self._on_after_results(receipt_payload, parsed_body)
                return self._outbound.TransportResponse(
                    status_code=django_response.status_code,
                    body=parsed_body,
                    headers=response_headers,
                )
            finally:
                # Close worker-thread DB connections immediately so pytest-django
                # transaction=True teardown never blocks on idle thread connections.
                if is_worker_thread:
                    connections.close_all()


def _write_fake_alk_bundle(root: Path, bundle_v2_module: Any) -> Any:
    root.mkdir(parents=True, exist_ok=True)
    schema_sql = b"CREATE TABLE accounts (id int);\n"
    seed_sql = b"INSERT INTO accounts VALUES (1);\n"
    file_entries: list[dict[str, Any]] = []
    for relative_path, content in (
        ("db/schema.sql", schema_sql),
        ("db/seed.sql", seed_sql),
    ):
        target = root / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)
        file_entries.append(
            {
                "path": relative_path,
                "sha256": hashlib.sha256(content).hexdigest(),
                "size": len(content),
            }
        )
    inputs_digest = bundle_v2_module.compute_inputs_digest(
        root,
        ["db/schema.sql"],
        ["db/seed.sql"],
        engine=bundle_v2_module.ManagedEngine.POSTGRES,
        version="16",
    )
    manifest_body: dict[str, Any] = {
        "schema_version": bundle_v2_module.BUNDLE_V2_SCHEMA_VERSION,
        "name": "contract-fake-world",
        "runtime": {
            "kind": "process",
            "control_service": "agent",
            "evidence_seam": "http_tool",
        },
        "processes": [
            {
                "name": "postgres",
                "kind": "managed",
                "engine": "postgres",
                "version": "16",
                "user": "svc-data",
                "depends_on": [],
            },
            {
                "name": "agent",
                "kind": "source",
                "working_directory": ".",
                "build_commands": [["echo", "ok"]],
                "run_command": ["python", "agent.py"],
                "environment": {"DATABASE_URL": "{{DATABASE_URL}}"},
                "secret_purposes": ["target_provider"],
                "user": "svc-agent",
                "depends_on": ["postgres"],
            },
        ],
        "capabilities": {
            "database": {
                "protocol": "postgres",
                "service": "postgres",
                "configuration_name": "DATABASE_URL",
            }
        },
        "readiness": [],
        "files": file_entries,
        "seed": {
            "stores": [
                {
                    "capability": "database",
                    "migrations": ["db/schema.sql"],
                    "seed_files": ["db/seed.sql"],
                    "baseline": {
                        "strategy": "template_database",
                        "inputs_digest": inputs_digest,
                    },
                    "sentinel": {
                        "query": "SELECT count(*) FROM accounts",
                        "expected": "1",
                    },
                }
            ]
        },
        "provenance": {
            "source_kind": "repository",
            "repository": "future-agi/contract-world",
            "source_digest": "c" * 64,
        },
        "metadata": {},
        "digest": "sha256:" + "0" * 64,
    }
    normalized = bundle_v2_module.EnvironmentBundleV2.model_validate(manifest_body)
    manifest_body["digest"] = bundle_v2_module.seal_bundle_v2(normalized)
    (root / "manifest.json").write_text(
        json.dumps(manifest_body, indent=2), encoding="utf-8"
    )
    return bundle_v2_module.EnvironmentBundleV2.model_validate(manifest_body)


class _ContractBundleSource:
    def __init__(self, bundle_v2_module: Any) -> None:
        self._bundle_v2 = bundle_v2_module

    def load(self, job: Any, *, source: Path, work_directory: Path) -> tuple[Any, Path]:
        del job, source
        bundle_dir = work_directory / "bundle"
        manifest = _write_fake_alk_bundle(bundle_dir, self._bundle_v2)
        return manifest, bundle_dir


class _ContractProvisioner:
    name = "fake-world-provisioner"

    def __init__(self, process_runtime_module: Any) -> None:
        self._runtime = process_runtime_module.EnvironmentRuntime(
            runtime_id="contract:w0",
            world_index=0,
            bundle_digest="contract-digest",
            state=process_runtime_module.RuntimeState.READY,
            endpoints={},
        )
        self._ready_state = process_runtime_module.RuntimeState.READY

    async def provision(
        self,
        bundle: Any,
        *,
        source: Path,
        bundle_dir: Path,
        work_directory: Path,
        contract: Any | None = None,
        instances: int = 1,
    ) -> list[Any]:
        del bundle, source, bundle_dir, work_directory, contract, instances
        return [self._runtime]

    async def reset(self, runtime: Any, *, work_directory: Path) -> None:
        del work_directory
        runtime.state = self._ready_state

    async def healthy(self, runtime: Any, *, work_directory: Path) -> bool:
        del runtime, work_directory
        return True

    async def close(self, *, work_directory: Path) -> None:
        del work_directory


class _ContractWorld:
    def __init__(self, world_index: int, rng: Any) -> None:
        self.world_index = world_index
        self.rng = rng

    def state(self, table: str | None = None) -> dict[str, list[dict[str, Any]]]:
        del table
        return {}

    def query(self, sql: str, params: Any = ()) -> list[dict[str, Any]]:
        del sql, params
        return []

    def read_only(self) -> _ContractWorld:
        return self


class _ContractWorldFactory:
    async def create(self, runtime: Any, *, rng: Any) -> _ContractWorld:
        return _ContractWorld(runtime.world_index, rng)


@dataclass
class _ContractSubGoal:
    name: str
    should_hold: bool = True
    judged: str = ""

    def check(self, world: Any, calls: Any) -> object:
        del world, calls
        return None if self.should_hold else "sub-goal failed"


@dataclass
class _ContractScenario:
    scenario_key: str
    scenario_id: str
    sub_goals: list[_ContractSubGoal]

    def setup(self, world: Any) -> object:
        del world
        return None

    def ready(self, world: Any) -> object:
        del world
        return None


class _ContractScenarioSource:
    """Provisions and begins scenarios against the real Django /scenarios/ endpoint."""

    def __init__(
        self,
        scenario_keys: tuple[str, ...],
        *,
        on_execution_created: Callable[[str], Any] | None = None,
    ) -> None:
        self._scenario_keys = scenario_keys
        self._on_execution_created = on_execution_created

    async def build(
        self,
        job: Any,
        bundle: Any,
        scenarios_client: Any,
        *,
        pool: Any,
        world_factory: Any,
        bundle_dir: Path,
    ) -> list[_ContractScenario]:
        del job, bundle, pool, world_factory, bundle_dir
        provisioned = await asyncio.to_thread(
            scenarios_client.provision,
            {
                "operation": "provision",
                "name": "Real ALK contract suite",
                "modality": "voice",
                "personas": [
                    {
                        "scenario_key": scenario_key,
                        "name": f"Contract persona {scenario_key}",
                        "role": "customer",
                        "situation": f"Exercise live-view contract for {scenario_key}",
                        "outcome": "Complete cleanly",
                    }
                    for scenario_key in self._scenario_keys
                ],
            },
        )
        scenario_ids = {
            entry["scenario_key"]: str(entry["scenario_id"])
            for entry in provisioned["scenarios"]
        }
        begun = await asyncio.to_thread(
            scenarios_client.begin,
            {
                "operation": "begin",
                "run_test_id": provisioned["run_test_id"],
                "scenario_keys": list(self._scenario_keys),
            },
        )
        if self._on_execution_created is not None:
            callback_result = self._on_execution_created(
                str(begun["test_execution_id"])
            )
            if asyncio.iscoroutine(callback_result):
                await callback_result
        return [
            _ContractScenario(
                scenario_key=scenario_key,
                scenario_id=scenario_ids[scenario_key],
                sub_goals=[_ContractSubGoal(name="contract_check", should_hold=True)],
            )
            for scenario_key in self._scenario_keys
        ]


def _write_alk_harness_job(
    *,
    job_path: Path,
    alk_job_module: Any,
    job_id: str,
    connector: str,
    scenario_count: int,
) -> None:
    from fi.simulate.runtime.spec import (
        RuntimeIsolation,
        RuntimeRequirements,
        SecretRef,
    )

    runtime = RuntimeRequirements(
        isolation=RuntimeIsolation.DEDICATED_VM,
        cpu_units=1,
    ).model_copy(update={"parallelism": 1})
    harness_job = alk_job_module.HarnessJob(
        job_id=job_id,
        run_id=f"run-{job_id}",
        execution=alk_job_module.ExecutionMode.HOSTED,
        source=alk_job_module.RepositorySource(
            kind=alk_job_module.SourceKind.GITHUB,
            repository="future-agi/contract-world",
            visibility=alk_job_module.SourceVisibility.PUBLIC,
            commit_sha="a" * 40,
        ),
        agent=alk_job_module.AgentConnection(
            connector=connector,
            secret_refs={
                "TARGET_API_KEY": SecretRef(
                    manager="platform-vault",
                    key="target-api-key",
                    purpose="target_provider",
                )
            },
        ),
        scenario_count=scenario_count,
        seed=42,
        runtime=runtime,
    )
    job_path.write_text(harness_job.model_dump_json(), encoding="utf-8")


def _assert_secret_absent_from_directory(
    root_dir: Path, secrets_to_forbid: tuple[str, ...]
) -> None:
    for file_path in root_dir.rglob("*"):
        if not file_path.is_file():
            continue
        raw_bytes = file_path.read_bytes()
        for secret in secrets_to_forbid:
            assert secret.encode("utf-8") not in raw_bytes, (
                f"secret {secret!r} leaked onto disk at {file_path}"
            )


def test_real_alk_vocabulary_and_schema_parity(
    organization: Any,
    workspace: Any,
) -> None:
    outbound, _, hosted_scheduler, _, _, _, _ = _import_real_alk_modules()

    assert {
        event_type.value for event_type in outbound.BEST_EFFORT_V14_EVENT_TYPES
    } == set(AlkV14EventType.values)
    assert {provider.value for provider in outbound.CallMonitorProvider} == set(
        CallMonitorProvider.values
    )
    assert {role.value for role in outbound.ScenarioTurnRole} == set(
        LiveTurnRole.values
    )
    assert {
        tool_status.value for tool_status in outbound.ScenarioTurnToolCallStatus
    } == set(LiveToolCallStatus.values)
    assert hosted_scheduler.PROVIDER_RATE_LIMITED == PROVIDER_RATE_LIMITED_CODE
    assert (
        hosted_scheduler._domain_for(hosted_scheduler.PROVIDER_RATE_LIMITED).value
        == PROVIDER_RATE_LIMITED_DOMAIN
    )
    assert outbound.EVENT_PAYLOAD_MAX_BYTES == _EVENT_PAYLOAD_MAX_BYTES

    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(
            connector=LiveAgentConnector.VAPI.value, scenario_count=1
        ),
        idempotency_key=f"lv-q5-cap-parity-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )
    assert parsed_capabilities.job_id == str(job.id)
    assert parsed_capabilities.attempt_id == str(capability.attempt.id)


def test_real_alk_hosted_entrypoint_vapi_full_lifecycle_against_local_platform(
    organization: Any,
    workspace: Any,
    user: Any,
    auth_client: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (
        outbound,
        hosted_entrypoint,
        hosted_scheduler,
        tool_trace_stream,
        alk_job,
        bundle_v2,
        process_runtime,
    ) = _import_real_alk_modules()

    scenario_keys = (
        "alk-vapi-turns-handoff__t1",
        "alk-vapi-pause-resume__t1",
        "alk-vapi-rate-limited__t1",
    )
    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(
            connector=LiveAgentConnector.VAPI.value,
            scenario_count=len(scenario_keys),
        ),
        idempotency_key=f"lv-q5-real-alk-vapi-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )
    cross_org_client = _create_cross_org_client()

    work_dir = tmp_path / "work"
    source_dir = work_dir / "source"
    output_dir = work_dir / "artifacts"
    source_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    job_path = tmp_path / "job.json"
    _write_alk_harness_job(
        job_path=job_path,
        alk_job_module=alk_job,
        job_id=str(job.id),
        connector=LiveAgentConnector.VAPI.value,
        scenario_count=len(scenario_keys),
    )

    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"TARGET_API_KEY": _SECRET_TURN_API_KEY}), encoding="utf-8"
    )
    sim_secrets_path = tmp_path / "sim_secrets.json"
    sim_secrets_path.write_text("{}", encoding="utf-8")

    forbidden_secrets = (
        _SECRET_VAPI_LISTEN_URL,
        _SECRET_VAPI_TOKEN,
        _SECRET_TURN_API_KEY,
    )
    retry_after_seconds = 30
    pause_clock_start = 1000.0
    pause_clock = _DeterministicPauseClock(start=pause_clock_start)

    execution_id_holder: list[str] = []
    trial_zero_call_id_holder: list[str] = []
    socket_holder: list[WebsocketCommunicator] = []
    loop_holder: list[asyncio.AbstractEventLoop] = []
    captured_30s_pause_snapshots: list[dict[str, Any]] = []
    captured_resume_snapshots: list[dict[str, Any]] = []
    captured_grading_snapshots: list[dict[str, Any]] = []
    captured_active_snapshots: list[dict[str, Any]] = []
    t3_last_event_check: dict[str, Any] = {}
    t2_observations: dict[str, Any] = {}
    t24_observations: dict[str, Any] = {}
    call_start_log: list[tuple[str, int, float]] = []

    pause_30s_seq_holder: list[int] = []
    provider_paused_30s_ingested: list[asyncio.Event] = []
    provider_resumed_after_30s_ingested: list[asyncio.Event] = []
    scenario_zero_receipt_ingested: list[asyncio.Event] = []

    async def on_execution_created(execution_id: str) -> None:
        execution_id_holder.append(execution_id)
        socket = await _connect_live_run_socket(
            user=user,
            organization=organization,
            workspace=workspace,
            test_execution_id=execution_id,
        )
        socket_holder.append(socket)

    def on_after_events(
        batch_events: list[dict[str, Any]], response_body: dict[str, Any]
    ) -> None:
        assert response_body["rejected"] == [], response_body
        if not execution_id_holder:
            return
        execution_id = execution_id_holder[0]
        for event in batch_events:
            event_type = event["type"]
            if (
                event_type == AlkV14EventType.PROVIDER_PAUSED.value
                and event["payload"].get("retry_after_s") == retry_after_seconds
            ):
                pause_30s_seq_holder.append(int(event["sequence"]))
                captured_30s_pause_snapshots.append(
                    _fetch_live_snapshot(auth_client, execution_id)
                )
                if loop_holder and provider_paused_30s_ingested:
                    loop_holder[0].call_soon_threadsafe(
                        provider_paused_30s_ingested[0].set
                    )
            elif event_type == AlkV14EventType.PROVIDER_RESUMED.value:
                captured_resume_snapshots.append(
                    _fetch_live_snapshot(auth_client, execution_id)
                )
                if (
                    pause_30s_seq_holder
                    and int(event["sequence"]) > pause_30s_seq_holder[0]
                    and loop_holder
                    and provider_resumed_after_30s_ingested
                ):
                    loop_holder[0].call_soon_threadsafe(
                        provider_resumed_after_30s_ingested[0].set
                    )
            elif event_type == AlkV14EventType.SCENARIO_GRADING.value:
                captured_grading_snapshots.append(
                    _fetch_live_snapshot(auth_client, execution_id)
                )

    def on_after_results(
        receipt_body: dict[str, Any], response_body: dict[str, Any]
    ) -> None:
        assert response_body.get("accepted") is True, response_body
        if (
            receipt_body.get("scenario_key") == scenario_keys[0]
            and execution_id_holder
            and trial_zero_call_id_holder
        ):
            _, post_receipt_detail = _fetch_live_trial_detail(
                auth_client, execution_id_holder[0], trial_zero_call_id_holder[0]
            )
            t2_observations["post_receipt_detail"] = post_receipt_detail
            if loop_holder and scenario_zero_receipt_ingested:
                loop_holder[0].call_soon_threadsafe(
                    scenario_zero_receipt_ingested[0].set
                )

    transport = _DjangoPlatformTransport(
        outbound_module=outbound,
        on_after_events=on_after_events,
        on_after_results=on_after_results,
    )
    storage = _InMemoryStorageClient()
    call_attempts: dict[str, int] = {}

    class _ContractVapiCallRunner:
        def __init__(self, adapter: Any, context: Any) -> None:
            self._adapter = adapter
            self._context = context

        async def run(self, scenario: _ContractScenario, runtime: Any) -> Any:
            del runtime
            attempt_count = call_attempts.get(scenario.scenario_key, 0) + 1
            call_attempts[scenario.scenario_key] = attempt_count
            call_start_log.append(
                (scenario.scenario_key, attempt_count, pause_clock.now())
            )
            execution_id = execution_id_holder[0]

            if scenario.scenario_key == scenario_keys[0]:
                expires_at = _format_rfc3339_millis(
                    datetime.now(UTC) + timedelta(minutes=10)
                )
                await self._adapter.call_connected(
                    scenario_key=scenario.scenario_key,
                    provider_call_id="vapi-real-alk-call-1",
                )
                await self._adapter.call_monitor(
                    scenario_key=scenario.scenario_key,
                    provider=outbound.CallMonitorProvider.VAPI,
                    listen_url=_SECRET_VAPI_LISTEN_URL,
                    expires_at=expires_at,
                )
                await self._adapter.heartbeat()

                before_poll = await _run_sync_db(
                    lambda: _fetch_live_snapshot(auth_client, execution_id)
                )
                await _run_sync_db(
                    lambda: HostedHarnessAttempt.no_workspace_objects.filter(
                        id=capability.attempt.id
                    ).update(heartbeat_at=timezone.now() + timedelta(minutes=3))
                )
                after_poll = await _run_sync_db(
                    lambda: _fetch_live_snapshot(auth_client, execution_id)
                )
                t3_last_event_check["before_poll"] = before_poll["run"]["last_event_at"]
                t3_last_event_check["after_poll"] = after_poll["run"]["last_event_at"]
                t3_last_event_check["cached_monitor_mid_call"] = await _run_sync_db(
                    lambda: get_listen_monitor(
                        execution_id=execution_id,
                        scenario_key=scenario.scenario_key,
                    )
                )
                _assert_secret_absent_from_directory(
                    work_dir, (_SECRET_VAPI_LISTEN_URL, _SECRET_VAPI_TOKEN)
                )

                await self._adapter.scenario_turn(
                    {
                        "scenario_key": scenario.scenario_key,
                        "turn": 0,
                        "role": outbound.ScenarioTurnRole.CALLER.value,
                        "participant": "caller",
                        "start_ms": 0,
                        "end_ms": 300,
                        "text": "Please refund duplicate charge #778.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    }
                )
                await self._adapter.scenario_turn(
                    {
                        "scenario_key": scenario.scenario_key,
                        "turn": 1,
                        "role": outbound.ScenarioTurnRole.AGENT.value,
                        "participant": "triage-agent",
                        "start_ms": 350,
                        "end_ms": 900,
                        "text": "Looking up charge #778 and routing to billing.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [
                            {
                                "id": "call-pending-1",
                                "name": "lookup_charge",
                                "status": outbound.ScenarioTurnToolCallStatus.PENDING.value,
                                "latency_ms": None,
                                "args_preview": '{"charge_id":"778"}',
                                "result_preview": "",
                            },
                            {
                                "id": "call-ok-1",
                                "name": "lookup_charge",
                                "status": outbound.ScenarioTurnToolCallStatus.OK.value,
                                "latency_ms": 37,
                                "args_preview": '{"charge_id":"778"}',
                                "result_preview": '{"duplicate":true}',
                            },
                            {
                                "id": "call-err-1",
                                "name": "verify_promo_code",
                                "status": outbound.ScenarioTurnToolCallStatus.ERROR.value,
                                "latency_ms": 18,
                                "args_preview": '{"code":"EXPIRED"}',
                                "result_preview": '{"error":"expired"}',
                            },
                        ],
                        "handoff": {
                            "from": "triage-agent",
                            "to": "billing-worker",
                        },
                    }
                )
                trace_event = tool_trace_stream.LiveTraceEvent(
                    call_id="mcp-trace-1",
                    name="mcp.billing.issue_refund",
                    status=outbound.ScenarioTurnToolCallStatus.OK,
                    latency_ms=54,
                    arguments={"charge_id": "778"},
                    result={"refund_id": "rf-778"},
                    participant="billing-worker",
                    role=outbound.ScenarioTurnRole.WORKER,
                    handoff_from="triage-agent",
                    handoff_to="billing-worker",
                    at=1.1,
                    ended_at=1.154,
                    source=tool_trace_stream.TraceSource.DB,
                    explicit_id=True,
                )
                mcp_turn_payload = tool_trace_stream.build_trace_turn_payload(
                    scenario_key=scenario.scenario_key,
                    turn=2,
                    role=outbound.ScenarioTurnRole.WORKER,
                    participant="billing-worker",
                    start_ms=1100,
                    end_ms=1300,
                    events=[trace_event],
                    handoff={"from": "triage-agent", "to": "billing-worker"},
                    secret_values=(_SECRET_TURN_API_KEY,),
                )
                await self._adapter.scenario_turn(mcp_turn_payload)

                oversized_tools = [
                    {
                        "id": f"bulk-tool-{index}",
                        "name": "mcp.audit.dump",
                        "status": outbound.ScenarioTurnToolCallStatus.OK.value,
                        "latency_ms": 10,
                        "args_preview": f"token={_SECRET_TURN_API_KEY} " + ("a" * 600),
                        "result_preview": "r" * 600,
                    }
                    for index in range(60)
                ]
                await self._adapter.scenario_turn(
                    {
                        "scenario_key": scenario.scenario_key,
                        "turn": 3,
                        "role": outbound.ScenarioTurnRole.AGENT.value,
                        "participant": "billing-worker",
                        "start_ms": 1400,
                        "end_ms": 1900,
                        "text": f"secret={_SECRET_TURN_API_KEY} " + ("z" * 12000),
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": oversized_tools,
                        "handoff": None,
                    }
                )
                await self._adapter.aflush_events()
                active_snapshot_now = await _run_sync_db(
                    lambda: _fetch_live_snapshot(auth_client, execution_id)
                )
                captured_active_snapshots.append(active_snapshot_now)
                trial_zero_call_id = next(
                    trial["call_execution_id"]
                    for trial in active_snapshot_now["trials"]
                    if trial["scenario_key"] == scenario.scenario_key
                )
                trial_zero_call_id_holder.append(trial_zero_call_id)

                pre_receipt_detail, _ = await _run_sync_db(
                    lambda: _assert_active_monitor_access_control(
                        auth_client=auth_client,
                        cross_org_client=cross_org_client,
                        test_execution_id=execution_id,
                        call_execution_id=trial_zero_call_id,
                        expected_mode=LiveListenMode.VAPI_WS.value,
                        expected_provider=CallMonitorProvider.VAPI.value,
                        expected_vapi_url=_SECRET_VAPI_LISTEN_URL,
                        forbidden_secrets=forbidden_secrets,
                    )
                )
                t2_observations["pre_receipt_detail"] = pre_receipt_detail

                transcript_bytes = _build_authoritative_transcript_bytes(
                    caller_text=_ALK_RECEIPT_CALLER_TEXT,
                    agent_text=_ALK_RECEIPT_AGENT_TEXT,
                    base_ts=datetime.now(UTC).timestamp(),
                )
                transcript_artifact = await self._adapter.upload_artifact(
                    transcript_bytes,
                    kind=outbound.ArtifactKind.TRANSCRIPT,
                    scenario_key=scenario.scenario_key,
                )
                call_now = outbound.format_rfc3339_millis(datetime.now(UTC))
                return hosted_scheduler.CallOutcome(
                    calls=(
                        hosted_scheduler.Call(
                            name="mcp.billing.issue_refund",
                            arguments={"charge_id": "778"},
                            result={"refund_id": "rf-778"},
                            ok=True,
                            error="",
                            refused=False,
                            at=1.1,
                        ),
                    ),
                    turns=9,
                    started_at=call_now,
                    ended_at=call_now,
                    duration_ms=1900,
                    transcript_artifact=transcript_artifact,
                    recording_artifacts=(),
                )

            if scenario.scenario_key == scenario_keys[1]:
                if attempt_count == 1:
                    await asyncio.wait_for(
                        scenario_zero_receipt_ingested[0].wait(), timeout=15.0
                    )
                    # T2: emit a late scenario_turn for scenario 0 after its receipt landed.
                    await self._adapter.scenario_turn(
                        {
                            "scenario_key": scenario_keys[0],
                            "turn": 99,
                            "role": outbound.ScenarioTurnRole.CALLER.value,
                            "participant": "caller",
                            "start_ms": 9900,
                            "end_ms": 9950,
                            "text": _LATE_LIVE_TURN_TEXT,
                            "truncated": False,
                            "interrupted": False,
                            "tool_calls": [],
                            "handoff": None,
                        }
                    )
                    await self._adapter.aflush_events()
                    _, post_late_detail = await _run_sync_db(
                        lambda: _fetch_live_trial_detail(
                            auth_client, execution_id, trial_zero_call_id_holder[0]
                        )
                    )
                    post_late_snapshot = await _run_sync_db(
                        lambda: _fetch_live_snapshot(auth_client, execution_id)
                    )
                    t2_observations["post_late_turn_detail"] = post_late_detail
                    t2_observations["post_late_turn_snapshot"] = post_late_snapshot

                    raise hosted_scheduler.ProviderRateLimitedError(
                        "Vapi 429 transient rate limit",
                        provider="vapi",
                        status_code=429,
                        retry_after_s=retry_after_seconds,
                    )
                await self._adapter.call_connected(
                    scenario_key=scenario.scenario_key,
                    provider_call_id="vapi-real-alk-call-2",
                )
                call_now = outbound.format_rfc3339_millis(datetime.now(UTC))
                return hosted_scheduler.CallOutcome(
                    calls=(
                        hosted_scheduler.Call(
                            name="lookup_account",
                            arguments={},
                            result="ok",
                            ok=True,
                            error="",
                            refused=False,
                            at=0.2,
                        ),
                    ),
                    turns=2,
                    started_at=call_now,
                    ended_at=call_now,
                    duration_ms=500,
                    transcript_artifact=None,
                    recording_artifacts=(),
                )

            raise hosted_scheduler.ProviderRateLimitedError(
                "Vapi 429 sustained rate limit",
                provider="vapi",
                status_code=429,
                retry_after_s=0,
            )

    deps = hosted_entrypoint.HostedEntrypointDeps(
        load_capabilities=lambda: parsed_capabilities,
        bundle_source=_ContractBundleSource(bundle_v2),
        scenario_source=_ContractScenarioSource(
            scenario_keys, on_execution_created=on_execution_created
        ),
        build_transport=lambda: transport,
        build_provider=lambda _caps, _transport: _ContractProvisioner(process_runtime),
        build_world_factory=lambda _source, _bundle: _ContractWorldFactory(),
        build_call_runner=lambda adapter, context: _ContractVapiCallRunner(
            adapter, context
        ),
        secrets_path=secrets_path,
        simulator_secrets_path=sim_secrets_path,
        cancel_path=tmp_path / "cancel.signal",
        heartbeat_interval_seconds=5.0,
        flush_interval_seconds=0.1,
        install_sigterm_handler=lambda _cancel: lambda: None,
    )

    real_scheduler_cls = hosted_entrypoint.HostedScheduler

    def _scheduler_with_deterministic_pause(*args: Any, **kwargs: Any) -> Any:
        kwargs["monotonic_clock"] = pause_clock.now
        kwargs["pause_sleep"] = pause_clock.sleep
        return real_scheduler_cls(*args, **kwargs)

    async def _run_job_with_ws_and_pause_driver() -> tuple[int, list[dict[str, Any]]]:
        loop_holder.append(asyncio.get_running_loop())
        paused_30s_event = asyncio.Event()
        resumed_after_30s_event = asyncio.Event()
        receipt_event = asyncio.Event()
        provider_paused_30s_ingested.append(paused_30s_event)
        provider_resumed_after_30s_ingested.append(resumed_after_30s_event)
        scenario_zero_receipt_ingested.append(receipt_event)

        async def _drive_retry_after_clock() -> None:
            await asyncio.wait_for(pause_clock.sleep_entered.wait(), timeout=20.0)
            await asyncio.wait_for(paused_30s_event.wait(), timeout=20.0)
            t24_observations["starts_at_pause"] = list(call_start_log)
            t24_observations["pause_started_at"] = pause_clock.now()

            # Advance halfway through Retry-After (15s of 30s): zero queued calls may start.
            pause_clock.advance(retry_after_seconds / 2)
            for _ in range(25):
                await asyncio.sleep(0)
            t24_observations["starts_before_deadline"] = list(call_start_log)
            t24_observations["resumed_during_half_window"] = (
                resumed_after_30s_event.is_set()
            )
            t24_observations["mid_pause_snapshot"] = await _run_sync_db(
                lambda: _fetch_live_snapshot(auth_client, execution_id_holder[0])
            )

            # Advance past the Retry-After deadline so queued calls resume and finish.
            pause_clock.advance(retry_after_seconds / 2)

        run_task = asyncio.create_task(
            hosted_entrypoint.run_job(job_path, source_dir, output_dir, deps=deps)
        )
        driver_task = asyncio.create_task(_drive_retry_after_clock())
        try:
            exit_code_value = await run_task
            await driver_task
            assert len(socket_holder) == 1
            ws_frames_collected = await _drain_live_socket_frames(socket_holder[0])
            return exit_code_value, ws_frames_collected
        finally:
            if not driver_task.done():
                driver_task.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await driver_task
            if socket_holder:
                await socket_holder[0].disconnect()

    caplog.clear()
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
        patch.object(
            hosted_entrypoint,
            "HostedScheduler",
            side_effect=_scheduler_with_deterministic_pause,
        ),
    ):
        exit_code, ws_frames = asyncio.run(_run_job_with_ws_and_pause_driver())

    assert exit_code == hosted_entrypoint.EXIT_OK
    terminal_events = [
        event
        for event in transport.sent_events
        if event["type"] == LiveViewEventType.TERMINAL.value
    ]
    assert len(terminal_events) == 1, transport.sent_events
    assert terminal_events[0]["payload"]["stage"] == "completed", terminal_events[0]
    assert transport.rejected_events == []
    assert all(
        exchange.status_code in {status.HTTP_200_OK, status.HTTP_201_CREATED}
        for exchange in transport.exchanges
    ), [
        (exchange.method, exchange.path, exchange.status_code, exchange.response_body)
        for exchange in transport.exchanges
        if exchange.status_code not in {status.HTTP_200_OK, status.HTTP_201_CREATED}
    ]

    record_cleanup(
        capability.attempt.id,
        provider_ref="contract-sandbox-alk-vapi",
        verified_absent=True,
    )
    execution_id = execution_id_holder[0]
    trial_zero_call_id = trial_zero_call_id_holder[0]
    sent_types = {event["type"] for event in transport.sent_events}
    assert set(AlkV14EventType.values) <= sent_types
    assert {
        LiveViewEventType.STAGE_CHANGED.value,
        LiveViewEventType.SCENARIO_STARTED.value,
        LiveViewEventType.CALL_CONNECTED.value,
        LiveViewEventType.TERMINAL.value,
    } <= sent_types

    # T3: heartbeat advances last_event_at; 15s attempt poll updates do not.
    assert t3_last_event_check["before_poll"] is not None
    assert t3_last_event_check["after_poll"] == t3_last_event_check["before_poll"]
    assert t3_last_event_check["cached_monitor_mid_call"] is not None
    assert (
        t3_last_event_check["cached_monitor_mid_call"]["listen_url"]
        == _SECRET_VAPI_LISTEN_URL
    )

    # T23: oversized turn truncated <= 32 KiB with secret redaction.
    truncated_turns = [
        event
        for event in transport.sent_events
        if event["type"] == AlkV14EventType.SCENARIO_TURN.value
        and event["payload"]["turn"] == 3
    ]
    assert len(truncated_turns) == 1
    assert truncated_turns[0]["payload"]["truncated"] is True
    assert (
        len(canonical_json_bytes(truncated_turns[0]["payload"]))
        <= _EVENT_PAYLOAD_MAX_BYTES
    )
    _assert_no_secrets_present(truncated_turns[0]["payload"], (_SECRET_TURN_API_KEY,))

    # T24: deterministic Retry-After clock blocked queued calls before deadline, then resumed.
    pause_deadline = pause_clock_start + retry_after_seconds
    assert pause_clock.requested_sleeps == [float(retry_after_seconds)]
    assert (
        t24_observations["starts_before_deadline"]
        == t24_observations["starts_at_pause"]
    )
    assert t24_observations["resumed_during_half_window"] is False
    mid_pause_banner = t24_observations["mid_pause_snapshot"]["run"]["pause"]
    assert mid_pause_banner is not None
    assert mid_pause_banner["provider"] == "vapi"
    assert mid_pause_banner["status_code"] == 429
    assert mid_pause_banner["retry_after_s"] == retry_after_seconds
    assert t24_observations["mid_pause_snapshot"]["run"]["counts"]["failed"] == 0
    post_pause_starts = call_start_log[len(t24_observations["starts_at_pause"]) :]
    assert post_pause_starts, "expected queued calls to start after Retry-After expired"
    assert all(
        started_at >= pause_deadline for _key, _attempt, started_at in post_pause_starts
    )
    retry_starts = [
        started_at
        for scenario_key, attempt_num, started_at in post_pause_starts
        if scenario_key == scenario_keys[1] and attempt_num == 2
    ]
    assert len(retry_starts) == 1
    assert retry_starts[0] >= pause_deadline

    assert len(captured_active_snapshots) == 1
    active_snapshot = captured_active_snapshots[0]
    assert active_snapshot["run"]["agent"]["multi_agent"] is True
    assert active_snapshot["run"]["listen_live"] == {
        "available": True,
        "reason": None,
    }
    active_trial_one = next(
        trial
        for trial in active_snapshot["trials"]
        if trial["scenario_key"] == scenario_keys[0]
    )
    assert active_trial_one["turn_count"] == 4

    assert len(captured_30s_pause_snapshots) >= 1
    pause_banner = captured_30s_pause_snapshots[0]["run"]["pause"]
    assert pause_banner is not None
    assert pause_banner["provider"] == "vapi"
    assert pause_banner["status_code"] == 429
    assert pause_banner["retry_after_s"] == retry_after_seconds
    assert captured_30s_pause_snapshots[0]["run"]["counts"]["failed"] == 0
    assert len(captured_resume_snapshots) >= 1
    assert captured_resume_snapshots[-1]["run"]["pause"] is None
    assert len(captured_grading_snapshots) >= 1

    # T2: GET /live/trials/{id}/ pre-receipt vs post-receipt vs post-late-turn vs final.
    pre_detail = t2_observations["pre_receipt_detail"]
    assert pre_detail["final"] is False
    assert [turn["text"] for turn in pre_detail["turns"][:2]] == [
        "Please refund duplicate charge #778.",
        "Looking up charge #778 and routing to billing.",
    ]

    post_receipt_detail = t2_observations["post_receipt_detail"]
    assert post_receipt_detail["final"] is True
    assert [turn["text"] for turn in post_receipt_detail["turns"]] == [
        _ALK_RECEIPT_CALLER_TEXT,
        _ALK_RECEIPT_AGENT_TEXT,
    ]

    post_late_detail = t2_observations["post_late_turn_detail"]
    assert post_late_detail["final"] is True
    assert [turn["text"] for turn in post_late_detail["turns"]] == [
        _ALK_RECEIPT_CALLER_TEXT,
        _ALK_RECEIPT_AGENT_TEXT,
    ]
    assert _LATE_LIVE_TURN_TEXT not in json.dumps(post_late_detail)
    post_late_trial_row = next(
        trial
        for trial in t2_observations["post_late_turn_snapshot"]["trials"]
        if trial["scenario_key"] == scenario_keys[0]
    )
    assert post_late_trial_row["state"] == LiveTrialState.DONE.value
    assert post_late_trial_row["verdict"] == LiveTrialVerdict.PASSED.value
    assert post_late_trial_row["turn_count"] == 9

    _, final_trial_detail = _fetch_live_trial_detail(
        auth_client, execution_id, trial_zero_call_id
    )
    assert final_trial_detail["final"] is True
    assert [turn["text"] for turn in final_trial_detail["turns"]] == [
        _ALK_RECEIPT_CALLER_TEXT,
        _ALK_RECEIPT_AGENT_TEXT,
    ]
    assert _LATE_LIVE_TURN_TEXT not in json.dumps(final_trial_detail)

    final_snapshot = _fetch_live_snapshot(auth_client, execution_id)
    assert final_snapshot["run"]["status"] == LiveRunStatus.COMPLETED.value
    final_trials = {trial["scenario_key"]: trial for trial in final_snapshot["trials"]}
    assert final_trials[scenario_keys[0]]["state"] == LiveTrialState.DONE.value
    assert final_trials[scenario_keys[0]]["verdict"] == LiveTrialVerdict.PASSED.value
    assert final_trials[scenario_keys[0]]["turn_count"] == 9
    assert final_trials[scenario_keys[1]]["state"] == LiveTrialState.DONE.value
    assert final_trials[scenario_keys[1]]["verdict"] == LiveTrialVerdict.PASSED.value
    assert final_trials[scenario_keys[2]]["state"] == LiveTrialState.INTERRUPTED.value
    assert final_trials[scenario_keys[2]]["verdict"] is None
    assert final_snapshot["run"]["counts"] == {
        "total": 3,
        "queued": 0,
        "running": 0,
        "grading": 0,
        "done": 2,
        "passed": 2,
        "failed": 0,
        "not_scored": 0,
        "interrupted": 1,
        "not_started": 0,
    }
    assert (
        get_listen_monitor(execution_id=execution_id, scenario_key=scenario_keys[0])
        is None
    )

    # T17: zero secret leaks across disk, DB, /live/, /live/events/, WS, public share, and logs.
    _assert_secret_absent_from_directory(work_dir, forbidden_secrets)
    db_events = list(
        HostedHarnessEvent.no_workspace_objects.filter(
            attempt=capability.attempt
        ).values("event_type", "payload", "accepted")
    )
    assert all(row["accepted"] for row in db_events)
    _assert_no_secrets_present(db_events, forbidden_secrets)

    live_events = _fetch_all_live_events(auth_client, execution_id)
    assert set(AlkV14EventType.values) <= {event["type"] for event in live_events}
    projected_turns = [
        event["payload"]
        for event in live_events
        if event["type"] == AlkV14EventType.SCENARIO_TURN.value
    ]
    assert len(projected_turns) == 5
    assert projected_turns[1]["handoff"] == {
        "from": "triage-agent",
        "to": "billing-worker",
    }
    assert {call["status"] for call in projected_turns[1]["tool_calls"]} == {
        LiveToolCallStatus.PENDING.value,
        LiveToolCallStatus.OK.value,
        LiveToolCallStatus.ERROR.value,
    }
    assert projected_turns[2]["tool_calls"][0]["name"] == "mcp.billing.issue_refund"
    assert projected_turns[3]["truncated"] is True
    _assert_no_secrets_present(live_events, forbidden_secrets)
    _assert_no_secrets_present(final_snapshot, forbidden_secrets)

    ws_event_frames = _assert_ws_seq_parity(
        ws_frames, live_events, require_full_history=False
    )
    assert any(frame["type"] == LiveWsFrameType.RESYNC.value for frame in ws_frames)
    assert set(AlkV14EventType.values) <= {
        frame["event"]["type"] for frame in ws_event_frames
    }
    _assert_no_secrets_present(ws_frames, forbidden_secrets)

    with caplog.at_level(logging.DEBUG):
        _assert_public_share_zero_leaks(
            auth_client=auth_client,
            test_execution_id=execution_id,
            forbidden_secrets=forbidden_secrets,
        )
    _assert_no_secrets_in_logs(caplog, forbidden_secrets)


def test_real_alk_hosted_entrypoint_livekit_call_monitor_against_local_platform(
    organization: Any,
    workspace: Any,
    user: Any,
    auth_client: Any,
    tmp_path: Path,
    caplog: pytest.LogCaptureFixture,
) -> None:
    (
        outbound,
        hosted_entrypoint,
        hosted_scheduler,
        _,
        alk_job,
        bundle_v2,
        process_runtime,
    ) = _import_real_alk_modules()

    scenario_key = "alk-livekit-monitor__t1"
    secret_refs = _create_livekit_secret_refs(
        organization, prefix=f"alk_{uuid.uuid4().hex[:8]}"
    )
    job, _ = create_hosted_job(
        organization,
        _platform_job_payload(
            connector=LiveAgentConnector.LIVEKIT.value,
            scenario_count=1,
            secret_refs=secret_refs,
        ),
        idempotency_key=f"lv-q5-real-alk-livekit-{uuid.uuid4().hex}",
        workspace=workspace,
    )
    capability = register_attempt(job.id, endpoint_base_url=_PLATFORM_BASE_URL)
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )
    cross_org_client = _create_cross_org_client()

    work_dir = tmp_path / "work"
    source_dir = work_dir / "source"
    output_dir = work_dir / "artifacts"
    source_dir.mkdir(parents=True, exist_ok=True)
    output_dir.mkdir(parents=True, exist_ok=True)
    job_path = tmp_path / "job.json"
    _write_alk_harness_job(
        job_path=job_path,
        alk_job_module=alk_job,
        job_id=str(job.id),
        connector=LiveAgentConnector.LIVEKIT.value,
        scenario_count=1,
    )
    secrets_path = tmp_path / "secrets.json"
    secrets_path.write_text(
        json.dumps({"TARGET_API_KEY": "livekit-contract-target-key"}),
        encoding="utf-8",
    )
    sim_secrets_path = tmp_path / "sim_secrets.json"
    sim_secrets_path.write_text("{}", encoding="utf-8")

    livekit_room_name = f"harness-{str(job.id)[:8]}-a{capability.attempt.attempt_number}-{scenario_key}-s1-contract"
    base_forbidden_secrets = (
        livekit_room_name,
        _LIVEKIT_ORIGIN_URL,
        _SECRET_LIVEKIT_API_KEY,
        _SECRET_LIVEKIT_API_SECRET,
    )
    execution_id_holder: list[str] = []
    socket_holder: list[WebsocketCommunicator] = []
    mid_call_observations: dict[str, Any] = {}

    async def on_execution_created(execution_id: str) -> None:
        execution_id_holder.append(execution_id)
        socket = await _connect_live_run_socket(
            user=user,
            organization=organization,
            workspace=workspace,
            test_execution_id=execution_id,
        )
        socket_holder.append(socket)

    transport = _DjangoPlatformTransport(outbound_module=outbound)
    storage = _InMemoryStorageClient()

    class _ContractLiveKitCallRunner:
        def __init__(self, adapter: Any, context: Any) -> None:
            self._adapter = adapter
            self._context = context

        async def run(self, scenario: _ContractScenario, runtime: Any) -> Any:
            del runtime
            execution_id = execution_id_holder[0]
            expires_at = _format_rfc3339_millis(
                datetime.now(UTC) + timedelta(minutes=10)
            )
            await self._adapter.call_connected(
                scenario_key=scenario.scenario_key,
                provider_call_id="lk-call-real-alk-1",
            )
            await self._adapter.call_monitor(
                scenario_key=scenario.scenario_key,
                provider=outbound.CallMonitorProvider.LIVEKIT,
                room_name=livekit_room_name,
                livekit_url=_LIVEKIT_TRAILING_SLASH_URL,
                expires_at=expires_at,
            )
            mid_snapshot = await _run_sync_db(
                lambda: _fetch_live_snapshot(auth_client, execution_id)
            )
            mid_call_observations["snapshot"] = mid_snapshot
            mid_call_observations["cached_monitor"] = await _run_sync_db(
                lambda: get_livekit_monitor(
                    execution_id=execution_id, scenario_key=scenario.scenario_key
                )
            )
            mid_call_observations["expires_at"] = expires_at
            call_execution_id = mid_snapshot["trials"][0]["call_execution_id"]
            _, minted_token = await _run_sync_db(
                lambda: _assert_active_monitor_access_control(
                    auth_client=auth_client,
                    cross_org_client=cross_org_client,
                    test_execution_id=execution_id,
                    call_execution_id=call_execution_id,
                    expected_mode=LiveListenMode.LIVEKIT.value,
                    expected_provider=CallMonitorProvider.LIVEKIT.value,
                    expected_livekit_url=_LIVEKIT_ORIGIN_URL,
                    expected_livekit_room=livekit_room_name,
                    expected_livekit_key=_SECRET_LIVEKIT_API_KEY,
                    expected_livekit_secret=_SECRET_LIVEKIT_API_SECRET,
                    forbidden_secrets=base_forbidden_secrets,
                )
            )
            mid_call_observations["minted_token"] = minted_token
            _assert_secret_absent_from_directory(work_dir, base_forbidden_secrets)

            call_now = outbound.format_rfc3339_millis(datetime.now(UTC))
            return hosted_scheduler.CallOutcome(
                calls=(
                    hosted_scheduler.Call(
                        name="lookup_account",
                        arguments={},
                        result="ok",
                        ok=True,
                        error="",
                        refused=False,
                        at=0.2,
                    ),
                ),
                turns=2,
                started_at=call_now,
                ended_at=call_now,
                duration_ms=400,
                transcript_artifact=None,
                recording_artifacts=(),
            )

    deps = hosted_entrypoint.HostedEntrypointDeps(
        load_capabilities=lambda: parsed_capabilities,
        bundle_source=_ContractBundleSource(bundle_v2),
        scenario_source=_ContractScenarioSource(
            (scenario_key,), on_execution_created=on_execution_created
        ),
        build_transport=lambda: transport,
        build_provider=lambda _caps, _transport: _ContractProvisioner(process_runtime),
        build_world_factory=lambda _source, _bundle: _ContractWorldFactory(),
        build_call_runner=lambda adapter, context: _ContractLiveKitCallRunner(
            adapter, context
        ),
        secrets_path=secrets_path,
        simulator_secrets_path=sim_secrets_path,
        cancel_path=tmp_path / "cancel.signal",
        heartbeat_interval_seconds=0.5,
        flush_interval_seconds=0.1,
        install_sigterm_handler=lambda _cancel: lambda: None,
    )

    async def _run_job_with_ws() -> tuple[int, list[dict[str, Any]]]:
        try:
            exit_code_value = await hosted_entrypoint.run_job(
                job_path, source_dir, output_dir, deps=deps
            )
            assert len(socket_holder) == 1
            ws_frames_collected = await _drain_live_socket_frames(socket_holder[0])
            return exit_code_value, ws_frames_collected
        finally:
            if socket_holder:
                await socket_holder[0].disconnect()

    caplog.clear()
    with (
        caplog.at_level(logging.DEBUG),
        patch(
            "simulate.services.hosted_harness_ingestion.get_storage_client",
            return_value=storage,
        ),
    ):
        exit_code, ws_frames = asyncio.run(_run_job_with_ws())

    assert exit_code == hosted_entrypoint.EXIT_OK
    terminal_events = [
        event
        for event in transport.sent_events
        if event["type"] == LiveViewEventType.TERMINAL.value
    ]
    assert len(terminal_events) == 1, transport.sent_events
    assert terminal_events[0]["payload"]["stage"] == "completed", terminal_events[0]
    assert transport.rejected_events == []
    assert not any(
        event["type"] == LiveViewEventType.SCENARIO_RETRIED.value
        for event in transport.sent_events
    )

    record_cleanup(
        capability.attempt.id,
        provider_ref="contract-sandbox-alk-livekit",
        verified_absent=True,
    )
    execution_id = execution_id_holder[0]
    minted_token = mid_call_observations["minted_token"]
    assert isinstance(minted_token, str) and minted_token
    all_forbidden_secrets = (*base_forbidden_secrets, minted_token)

    assert mid_call_observations["snapshot"]["run"]["listen_live"] == {
        "available": True,
        "reason": None,
    }
    assert mid_call_observations["cached_monitor"] is not None
    assert mid_call_observations["cached_monitor"]["room_name"] == livekit_room_name
    assert mid_call_observations["cached_monitor"]["livekit_url"] == _LIVEKIT_ORIGIN_URL
    assert (
        get_livekit_monitor(execution_id=execution_id, scenario_key=scenario_key)
        is None
    )
    final_snapshot = _fetch_live_snapshot(auth_client, execution_id)
    assert final_snapshot["run"]["status"] == LiveRunStatus.COMPLETED.value
    assert final_snapshot["trials"][0]["state"] == LiveTrialState.DONE.value
    assert final_snapshot["trials"][0]["verdict"] == LiveTrialVerdict.PASSED.value
    _assert_no_secrets_present(final_snapshot, all_forbidden_secrets)

    stored_monitor = HostedHarnessEvent.no_workspace_objects.get(
        attempt=capability.attempt,
        event_type=AlkV14EventType.CALL_MONITOR.value,
    )
    assert stored_monitor.accepted is True
    assert stored_monitor.payload == {
        "scenario_key": scenario_key,
        "provider": CallMonitorProvider.LIVEKIT.value,
        "expires_at": mid_call_observations["expires_at"],
        "redacted": True,
    }
    _assert_no_secrets_present(stored_monitor.payload, all_forbidden_secrets)

    live_events = _fetch_all_live_events(auth_client, execution_id)
    monitor_events = [
        event
        for event in live_events
        if event["type"] == AlkV14EventType.CALL_MONITOR.value
    ]
    assert len(monitor_events) == 1
    _assert_no_secrets_present(monitor_events, all_forbidden_secrets)

    ws_event_frames = _assert_ws_seq_parity(
        ws_frames, live_events, require_full_history=False
    )
    ws_monitor_frames = [
        frame
        for frame in ws_event_frames
        if frame["event"]["type"] == AlkV14EventType.CALL_MONITOR.value
    ]
    assert len(ws_monitor_frames) == 1
    _assert_no_secrets_present(ws_frames, all_forbidden_secrets)

    with caplog.at_level(logging.DEBUG):
        _assert_public_share_zero_leaks(
            auth_client=auth_client,
            test_execution_id=execution_id,
            forbidden_secrets=all_forbidden_secrets,
        )
    _assert_no_secrets_in_logs(
        caplog,
        (
            livekit_room_name,
            _SECRET_LIVEKIT_API_KEY,
            _SECRET_LIVEKIT_API_SECRET,
            minted_token,
        ),
    )


def test_real_alk_events_client_unknown_future_event_t4_against_local_platform(
    organization: Any,
    workspace: Any,
    user: Any,
    auth_client: Any,
    tmp_path: Path,
) -> None:
    outbound, _, _, _, _, _, _ = _import_real_alk_modules()
    scenario_key = "alk-unknown-event-t4__t1"
    _, capability, execution, _ = _create_provisioned_run(
        organization,
        workspace,
        connector=LiveAgentConnector.VAPI.value,
        scenario_keys=(scenario_key,),
    )
    parsed_capabilities = outbound.HostedCapabilities.model_validate(
        capability.document
    )
    transport = _DjangoPlatformTransport(outbound_module=outbound)
    spool = outbound.OutboundSpool(tmp_path / "spool", "events", sequenced=True)
    builder = parsed_capabilities.event_builder()
    now = datetime.now(UTC)

    def _run_sync_steps() -> list[dict[str, Any]]:
        try:
            spool.append(
                builder(
                    event_id=f"evt_hb1_{uuid.uuid4().hex[:8]}",
                    stage=outbound.HarnessStage.RUNNING,
                    type=outbound.OutboundEventType.HEARTBEAT,
                    payload={"active": [scenario_key], "queued": 0},
                    emitted_at=now,
                )
            )
            unknown_payload = {"scenario_key": scenario_key, "future_flag": True}
            spool.append(
                {
                    "event_id": f"evt_future_{uuid.uuid4().hex[:8]}",
                    "job_id": parsed_capabilities.job_id,
                    "attempt_id": parsed_capabilities.attempt_id,
                    "attempt_number": parsed_capabilities.attempt_number,
                    "emitted_at": outbound.format_rfc3339_millis(
                        now + timedelta(seconds=1)
                    ),
                    "stage": outbound.HarnessStage.RUNNING.value,
                    "type": "future_telemetry_v2",
                    "payload": unknown_payload,
                    "digest": outbound.event_payload_digest(unknown_payload),
                }
            )
            spool.append(
                builder(
                    event_id=f"evt_turn1_{uuid.uuid4().hex[:8]}",
                    stage=outbound.HarnessStage.RUNNING,
                    type=outbound.OutboundEventType.SCENARIO_TURN,
                    payload={
                        "scenario_key": scenario_key,
                        "turn": 0,
                        "role": outbound.ScenarioTurnRole.CALLER.value,
                        "participant": "caller",
                        "start_ms": 0,
                        "end_ms": 200,
                        "text": "Post-unknown turn still delivered.",
                        "truncated": False,
                        "interrupted": False,
                        "tool_calls": [],
                        "handoff": None,
                    },
                    emitted_at=now + timedelta(seconds=2),
                )
            )

            events_client = outbound.EventsClient(
                parsed_capabilities,
                spool,
                transport,
                retry_policy=outbound.RetryPolicy(max_attempts=1),
            )
            flush_result = events_client.flush()
            assert flush_result.error is None
            assert flush_result.acked_through_sequence == 3
            assert len(flush_result.rejected) == 1
            assert flush_result.rejected[0]["sequence"] == 2
            assert flush_result.rejected[0]["code"] == "event_type_unknown"
            assert spool.watermark() == 3
            assert spool.pending_since_watermark() == []

            spool.append(
                builder(
                    event_id=f"evt_hb2_{uuid.uuid4().hex[:8]}",
                    stage=outbound.HarnessStage.RUNNING,
                    type=outbound.OutboundEventType.HEARTBEAT,
                    payload={"active": [scenario_key], "queued": 0},
                    emitted_at=now + timedelta(seconds=3),
                )
            )
            follow_up = events_client.flush()
            assert follow_up.error is None
            assert follow_up.rejected == []
            assert follow_up.acked_through_sequence == 4
        finally:
            with contextlib.suppress(Exception):
                spool.close()

        snapshot = _fetch_live_snapshot(auth_client, execution.id)
        assert snapshot["run"]["status"] == LiveRunStatus.RUNNING.value
        assert snapshot["trials"][0]["turn_count"] == 1
        live_events = _fetch_all_live_events(auth_client, execution.id)
        assert [event["type"] for event in live_events] == [
            AlkV14EventType.HEARTBEAT.value,
            AlkV14EventType.SCENARIO_TURN.value,
            AlkV14EventType.HEARTBEAT.value,
        ]
        return live_events

    async def _run_with_live_socket() -> tuple[
        list[dict[str, Any]], list[dict[str, Any]]
    ]:
        socket = await _connect_live_run_socket(
            user=user,
            organization=organization,
            workspace=workspace,
            test_execution_id=execution.id,
        )
        try:
            live_events = await _run_sync_db(_run_sync_steps)
            ws_frames = await _drain_live_socket_frames(socket)
            return live_events, ws_frames
        finally:
            await socket.disconnect()

    live_events, ws_frames = asyncio.run(_run_with_live_socket())
    _assert_ws_seq_parity(ws_frames, live_events, require_full_history=True)

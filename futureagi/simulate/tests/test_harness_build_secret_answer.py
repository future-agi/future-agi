"""Secret-safe park-and-relaunch tests for PLAT-3 §6.6 ``answer_build_secret``."""

from __future__ import annotations

import json
import logging
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone
from rest_framework.test import APIClient

from simulate.models import (
    AgentDefinition,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
    HostedHarnessSecret,
)
from simulate.services.harness_agent_versions import create_agent_version
from simulate.services.harness_build_questions import (
    ANSWER_PATH,
    REQUEST_PATH,
    activate_pending_agent_version,
    answer_build_secret,
    open_warm_question,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_conversation import enqueue_message
from simulate.services.hosted_harness_diagnostics import (
    cache_attempt_redaction_values,
    cached_attempt_redaction_values,
    redaction_values,
)
from simulate.services.hosted_harness_gateway import (
    PlatformSecretResolver,
    prepare_dispatch_payload,
)

pytestmark = pytest.mark.django_db

SECRET_VALUE = "amap-live-secret-998877665544332211"
QID = "q_abcdef0123456789"
RUNNING = "simulate.temporal.client.hosted_harness_gateway_workflow_running"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"


class _FakeWarmSecretSandbox:
    def __init__(self, qid: str):
        self.id = "sbx-secret-1"
        self.files: dict[str, bytes] = {
            REQUEST_PATH: json.dumps(
                {
                    "schema_version": 1,
                    "question_id": qid,
                    "type": "supply_missing_env_var",
                    "subject": "AMAP_API_KEY",
                    "secret": True,
                    "options": [],
                    "evidence": [{"path": "trip_planner/tools.py", "line": 18}],
                    "reason_code": "runtime_env_var_missing",
                    "asked_at": 1765450000.0,
                }
            ).encode("utf-8")
        }
        self.uploads: list[tuple[str, bytes]] = []
        self.process = self
        self.fs = self

    def exec(self, command: str, timeout: int = 15):
        if REQUEST_PATH in command and REQUEST_PATH in self.files:
            return SimpleNamespace(exit_code=0, result=self.files[REQUEST_PATH])
        return SimpleNamespace(exit_code=44, result="")

    def upload_file(self, data: bytes, path: str) -> None:
        self.files[path] = data
        self.uploads.append((path, data))


def _make_versioned_job(organization, workspace, user, settings):
    settings.HARNESS_VERSIONING_ENABLED = True
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    definition = AgentDefinition.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="Trip Planner",
        inbound=False,
    )
    parent_version = create_agent_version(
        definition,
        parent=None,
        env=None,
        source={"kind": "github", "repository": "acme/trip-planner"},
        secret_values={"OPENAI_API_KEY": "sk-existing-parent-value-0000000000"},
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
        user=user,
        activate=False,
    )
    parent_version.status = AgentVersion.StatusChoices.ACTIVE
    parent_version.save(update_fields=["status", "updated_at"])
    HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=parent_version
    ).update(preflight_status=HarnessAgentVersionRuntime.PreflightStatus.PASSED)

    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        agent_version=parent_version,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.RUNNING,
        current_stage="validating_environment",
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        scenario_count=1,
        payload={
            "source": {"kind": "github", "repository": "acme/trip-planner"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "retry": {
                "max_infrastructure_attempts": 3,
                "initial_backoff_seconds": 5,
                "max_backoff_seconds": 60,
            },
            "metadata": {
                "input_requests": {"version": 1, "warm_seconds": 600},
            },
        },
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=now + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-secret-1",
    )
    sandbox = _FakeWarmSecretSandbox(QID)
    open_warm_question(
        job,
        attempt,
        {
            "schema_version": 2,
            "source": "build",
            "kind": "build_question",
            "question_id": QID,
            "type": "supply_missing_env_var",
            "subject": "AMAP_API_KEY",
            "secret": True,
            "multi": False,
            "options": [],
            "options_only": False,
            "evidence": [{"path": "trip_planner/tools.py", "line": 18}],
            "title": "AMAP_API_KEY is needed to run your agent",
            "body": "Your code reads AMAP_API_KEY at trip_planner/tools.py:18, but it isn't set.",
            "primary_label": "Add and continue",
            "helper_text": "Stored encrypted. Never shown to the build agent or in logs.",
            "warm_until": None,
            "parked": False,
            "expires_at": None,
        },
        sandbox,
    )
    return job, attempt, parent_version, sandbox


def test_secret_answer_mints_child_version_parks_warm_and_never_leaks(
    organization, workspace, user, settings, caplog
):
    caplog.set_level(logging.DEBUG)
    job, attempt, parent_version, sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )

    resp = answer_build_secret(
        job,
        question_id=QID,
        value=SECRET_VALUE,
        user=user,
        sandbox=sandbox,
    )
    assert resp == {"status": "accepted"}

    job.refresh_from_db()
    parent_version.refresh_from_db()

    # 1. Warm sandbox received park_now ONLY — never the secret value.
    answer_uploads = [body for p, body in sandbox.uploads if p == ANSWER_PATH]
    assert len(answer_uploads) == 1
    uploaded_doc = json.loads(answer_uploads[0].decode("utf-8"))
    assert uploaded_doc == {
        "schema_version": 1,
        "question_id": QID,
        "action": "park_now",
    }
    assert SECRET_VALUE not in answer_uploads[0].decode("utf-8")

    # 2. Child version created with activate=False; parent remains active & job's agent_version unchanged until build completes.
    pending_id = job.payload["metadata"]["pending_agent_version_id"]
    assert pending_id != str(parent_version.id)
    child = AgentVersion.no_workspace_objects.get(id=pending_id)
    assert child.status == "draft"
    assert job.agent_version_id == parent_version.id

    # 3. build_inputs stores secret_ref_alias with value=None (never the secret value).
    pending_id = job.payload["metadata"]["pending_agent_version_id"]
    entry = job.payload["metadata"]["build_inputs"][QID]
    assert entry == {
        "type": "supply_missing_env_var",
        "subject": "AMAP_API_KEY",
        "value": None,
        "secret_ref_alias": "AMAP_API_KEY",
        "agent_version_id": str(pending_id),
    }

    # 4. ZERO occurrences of SECRET_VALUE in messages, job payload, dispatched job.json, attempts, or logs.
    messages = list(
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job=job
        )
    )
    for msg in messages:
        assert SECRET_VALUE not in (msg.content or "")
        assert SECRET_VALUE not in json.dumps(msg.payload or {}, default=str)
    assert SECRET_VALUE not in json.dumps(job.payload or {}, default=str)
    dispatched = prepare_dispatch_payload(job.payload, {}, job=job)
    assert SECRET_VALUE not in json.dumps(dispatched, default=str)
    assert SECRET_VALUE not in caplog.text

    # 5. Relaunch secret resolver resolves AMAP_API_KEY from the child version AND redaction cache includes it.
    resolved = PlatformSecretResolver().resolve(job)
    assert resolved["AMAP_API_KEY"] == SECRET_VALUE
    attempt2 = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=2,
        token_hash="u" * 64,
        fence_hash="g" * 64,
        expires_at=timezone.now() + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.PROVISIONING,
    )
    cache_attempt_redaction_values(attempt2.id, redaction_values(resolved))
    cached = cached_attempt_redaction_values(attempt2.id)
    assert cached is not None
    assert SECRET_VALUE in cached

    # 6. On build success, child version runs preflight_agent_version(..., activate=True) and activates.
    with patch(
        "simulate.services.harness_agent_versions._run_preflight",
        return_value=(True, {"ready": True, "checks": []}),
    ) as run_preflight:
        assert activate_pending_agent_version(job) is True
        assert run_preflight.called
    job.refresh_from_db()
    child.refresh_from_db()
    assert job.agent_version_id == child.id
    assert "pending_agent_version_id" not in job.payload["metadata"]


def test_user_response_to_secret_question_returns_400_and_writes_no_message(
    organization, workspace, user, settings
):
    job, _attempt, _parent, _sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
    msg_id = conv.blocking_input["message_id"]
    before_count = conv.messages.count()

    with pytest.raises(HostedHarnessError) as exc_info:
        enqueue_message(
            job,
            content=SECRET_VALUE,
            client_request_id="req-secret-in-chat-1",
            kind="user_response",
            reply_to=msg_id,
            user=user,
        )
    assert exc_info.value.code == "secret_answer_requires_secure_field"
    assert exc_info.value.status_code == 400
    assert conv.messages.count() == before_count
    for msg in conv.messages.all():
        assert SECRET_VALUE not in (msg.content or "")


def test_secret_mint_failure_rolls_back_created_secrets(
    organization, workspace, user, settings
):
    job, _attempt, _parent, sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    before_secrets = HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization
    ).count()

    with patch(
        "simulate.services.harness_agent_versions.change_credentials",
        side_effect=RuntimeError("vault write failed"),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            answer_build_secret(
                job,
                question_id=QID,
                value=SECRET_VALUE,
                user=user,
                sandbox=sandbox,
            )
    assert exc_info.value.code == "build_secret_store_failed"
    assert exc_info.value.status_code == 400
    after_secrets = HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization
    ).count()
    assert after_secrets == before_secrets
    assert [p for p, _ in sandbox.uploads if p == ANSWER_PATH] == []


@pytest.mark.parametrize(
    ("lookup", "status", "code"),
    [
        ({"return_value": True}, 409, "build_still_stopping"),
        (
            {"side_effect": RuntimeError("temporal down")},
            503,
            "scheduler_unavailable",
        ),
    ],
)
def test_parked_secret_answer_keeps_nothing_while_previous_workflow_returns(
    organization, workspace, user, settings, lookup, status, code
):
    job, attempt, parent_version, _sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    # Parked on the secret question with its sandbox cleanup verified, while its
    # gateway workflow may still be returning.
    attempt.cleanup_verified_at = timezone.now()
    attempt.state = HostedHarnessAttempt.State.COMPLETED
    attempt.save(update_fields=["cleanup_verified_at", "state"])
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["build_parked"] = {
        "question_id": QID,
        "parked_at": timezone.now().isoformat(),
        "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        "attempt_number": 1,
    }
    job.save(update_fields=["state", "current_stage", "payload", "updated_at"])
    conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
    versions_before = AgentVersion.no_workspace_objects.filter(
        agent_definition_id=parent_version.agent_definition_id
    ).count()
    secrets_before = HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization
    ).count()
    messages_before = conv.messages.count()

    with (
        patch(RUNNING, **lookup) as running,
        patch(START) as start,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        answer_build_secret(
            job,
            question_id=QID,
            value=SECRET_VALUE,
            user=user,
            base_url="https://api.futureagi.test",
        )

    assert exc_info.value.code == code
    assert exc_info.value.status_code == status
    if status == 503:
        assert exc_info.value.retryable is True
    running.assert_called_once_with(str(job.id))
    start.assert_not_called()
    job.refresh_from_db()
    conv.refresh_from_db()
    assert job.state == HostedHarnessJob.State.PARKED
    assert job.agent_version_id == parent_version.id
    metadata = job.payload["metadata"]
    assert metadata["build_parked"]["question_id"] == QID
    assert QID not in (metadata.get("build_inputs") or {})
    assert "pending_agent_version_id" not in metadata
    assert "AMAP_API_KEY" not in (job.payload["agent"].get("secret_refs") or {})
    assert (
        AgentVersion.no_workspace_objects.filter(
            agent_definition_id=parent_version.agent_definition_id
        ).count()
        == versions_before
    )
    assert (
        HostedHarnessSecret.no_workspace_objects.filter(
            organization=organization
        ).count()
        == secrets_before
    )
    assert conv.messages.count() == messages_before
    assert conv.blocking_input["question_id"] == QID


def test_secret_endpoint_http_post_accepts_and_never_echoes(
    organization, workspace, user, settings
):
    job, _attempt, _parent, sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    client = APIClient()
    client.force_authenticate(user=user)
    with patch(
        "simulate.services.harness_build_questions._live_sandbox_for_job",
        return_value=sandbox,
    ):
        response = client.post(
            f"/simulate/api/harness-jobs/{job.id}/build-questions/{QID}/secret/",
            {"value": SECRET_VALUE},
            format="json",
            HTTP_X_WORKSPACE_ID=str(workspace.id),
        )
    assert response.status_code == 200, response.content
    assert response.json() == {"status": "accepted"}
    assert SECRET_VALUE not in response.content.decode("utf-8")


def test_p0_1_otel_middleware_never_captures_build_question_secret_body(settings):
    """P0-1: POST /simulate/api/harness-jobs/<id>/build-questions/<qid>/secret/ must never
    capture request body into OpenTelemetry span attributes."""
    from django.http import JsonResponse
    from django.test import RequestFactory

    from tfc.telemetry.middleware import OTelContextMiddleware, is_sensitive_body_path

    settings.OTEL_CAPTURE_REQUEST_BODY = True
    canary = "super-secret-otel-canary-98765"
    path = f"/simulate/api/harness-jobs/{uuid4()}/build-questions/{QID}/secret/"
    assert is_sensitive_body_path(path, "POST") is True

    captured_attrs: dict[str, object] = {}

    class _RecordingSpan:
        def is_recording(self) -> bool:
            return True

        def set_attribute(self, key: str, value: object) -> None:
            captured_attrs[key] = value

    req = RequestFactory().post(
        path,
        data=json.dumps({"value": canary}),
        content_type="application/json",
    )
    mw = OTelContextMiddleware(lambda _request: JsonResponse({"status": "accepted"}))
    with patch("opentelemetry.trace.get_current_span", return_value=_RecordingSpan()):
        resp = mw(req)

    assert resp.status_code == 200
    assert captured_attrs, "expected OTel middleware to attach non-sensitive span attrs"
    for attr_key, attr_val in captured_attrs.items():
        assert canary not in str(attr_val), (
            f"secret canary leaked into OTel span attribute {attr_key}"
        )


def test_p0_2_reserved_metadata_and_cross_agent_pending_version_blocked(
    organization, workspace, user, settings
):
    """P0-2: client-supplied build metadata is rejected at create time, stripped by
    _SERVER_ONLY_METADATA, and PlatformSecretResolver / activate_pending_agent_version
    refuse both unbacked pending_agent_version_id and cross-agent versions in the same org."""
    from rest_framework.exceptions import ValidationError

    from simulate.serializers.harness_job import HarnessJobCreateSerializer
    from simulate.services.hosted_harness_gateway import (
        _SERVER_ONLY_METADATA,
        PlatformSecretResolver,
    )

    # 1. Create serializer rejects ALL server-owned build-question/override metadata keys.
    ser = HarnessJobCreateSerializer()
    for key in (
        "pending_agent_version_id",
        "build_inputs",
        "build_overrides",
        "build_questions",
        "build_parked",
        "input_requests",
        "rejected_input_requests",
        "authoring_uncertified",
        "resume_point",
    ):
        with pytest.raises(ValidationError):
            ser.validate_metadata({key: "spoofed"})

    # 2. _SERVER_ONLY_METADATA strips all server-only keys from guest dispatch payload.
    for key in (
        "pending_agent_version_id",
        "build_questions",
        "build_parked",
        "input_requests",
        "rejected_input_requests",
        "authoring_uncertified",
        "resume_point",
    ):
        assert key in _SERVER_ONLY_METADATA

    from simulate.models import HarnessAgentVersionRuntime

    # 3. Create a second (victim) agent in the SAME organization with its own secret!
    job, _attempt, _parent, _sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    victim_secret = "victim-secret-never-steal-42"
    victim_agent = AgentDefinition.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        agent_name="victim-agent",
        inbound=False,
    )
    victim_version = create_agent_version(
        victim_agent,
        source={"kind": "github", "repository": "acme/victim"},
        agent_payload={
            "connector": "chat",
            "secret_refs": {"VICTIM_KEY": {"manager": "agent_version"}},
        },
        secret_values={"VICTIM_KEY": victim_secret},
        user=user,
        parent=None,
        env=None,
        trigger=HarnessAgentVersionRuntime.Trigger.CREATION,
    )

    # 3a. Bare unbacked pending_agent_version_id -> refused by both resolver & activation.
    job.payload["agent"]["secret_refs"] = {
        "VICTIM_KEY": {
            "manager": "agent_version",
            "key": "VICTIM_KEY",
            "purpose": "target_provider",
        }
    }
    job.payload["metadata"]["pending_agent_version_id"] = str(victim_version.id)
    job.save(update_fields=["payload"])

    with pytest.raises(HostedHarnessError):
        PlatformSecretResolver().resolve(job)
    assert activate_pending_agent_version(job) is False

    # 3b. Even if attacker also forged build_inputs[qid].agent_version_id pointing to
    # victim_version in the SAME org, agent_definition_id mismatch MUST block it!
    job.payload["metadata"]["build_inputs"] = {
        QID: {
            "type": "supply_missing_env_var",
            "subject": "VICTIM_KEY",
            "value": None,
            "secret_ref_alias": "VICTIM_KEY",
            "agent_version_id": str(victim_version.id),
        }
    }
    job.save(update_fields=["payload"])

    with pytest.raises(HostedHarnessError):
        PlatformSecretResolver().resolve(job)
    assert activate_pending_agent_version(job) is False

    # 3c. prepare_dispatch_payload strips internal agent_version_id from guest build_inputs.
    dispatched = prepare_dispatch_payload(job.payload, {}, job=job)
    assert "pending_agent_version_id" not in dispatched["metadata"]
    assert "agent_version_id" not in dispatched["metadata"]["build_inputs"][QID]


def test_simulation_run_never_inherits_or_resolves_pending_agent_version(
    organization, workspace, user, settings
):
    """P1 regression: a simulation run (environment_id != None) never inherits
    pending_agent_version_id / build-question metadata via RUN_DROPPED_METADATA, and
    verified_pending_agent_version refuses runs so PlatformSecretResolver always uses
    the run's own pinned version."""
    from simulate.services.harness_build_questions import verified_pending_agent_version
    from simulate.services.hosted_harness import RUN_DROPPED_METADATA
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver

    for key in (
        "pending_agent_version_id",
        "build_inputs",
        "build_questions",
        "build_parked",
        "rejected_input_requests",
        "input_requests",
        "resume_point",
        "authoring_uncertified",
    ):
        assert key in RUN_DROPPED_METADATA

    job, _attempt, parent_version, sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    answer_build_secret(
        job,
        question_id=QID,
        value=SECRET_VALUE,
        user=user,
        sandbox=sandbox,
    )
    job.refresh_from_db()
    pending_id = job.payload["metadata"]["pending_agent_version_id"]
    assert pending_id

    from simulate.services.harness_credentials import agent_version_secret_ref

    # Construct a simulation run pointing at this environment (even if pending_id and
    # backed build_inputs were somehow still present on its payload).
    now = timezone.now()
    run_payload = json.loads(json.dumps(job.payload))
    run_payload["agent"]["secret_refs"] = {
        "EXISTING_KEY": agent_version_secret_ref("EXISTING_KEY"),
        "AMAP_API_KEY": agent_version_secret_ref("AMAP_API_KEY"),
    }
    run_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=job,
        agent_version=parent_version,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.QUEUED,
        current_stage="queued",
        current_attempt_number=0,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        scenario_count=1,
        payload=run_payload,
    )
    assert verified_pending_agent_version(run_job) is None
    # Parent version does NOT hold AMAP_API_KEY (only the unactivated child does) ->
    # PlatformSecretResolver MUST resolve against parent_version and fail, NOT steal child!
    with pytest.raises(HostedHarnessError) as exc_info:
        PlatformSecretResolver().resolve(run_job)
    assert exc_info.value.code == "credential_unavailable"


@pytest.mark.django_db(transaction=True)
def test_parked_secret_answer_checks_workflow_outside_atomic_block_and_marks_409_retryable(
    organization, workspace, user, settings
):
    from django.db import connection

    job, attempt, _parent_version, _sandbox = _make_versioned_job(
        organization, workspace, user, settings
    )
    attempt.cleanup_verified_at = timezone.now()
    attempt.state = HostedHarnessAttempt.State.COMPLETED
    attempt.save(update_fields=["cleanup_verified_at", "state"])
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["build_parked"] = {
        "question_id": QID,
        "parked_at": timezone.now().isoformat(),
        "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        "attempt_number": 1,
    }
    job.save(update_fields=["state", "current_stage", "payload", "updated_at"])

    seen_atomic_states: list[bool] = []

    def _running(job_id: str) -> bool:
        assert job_id == str(job.id)
        seen_atomic_states.append(connection.in_atomic_block)
        return True

    with (
        patch(RUNNING, side_effect=_running),
        patch(START) as start,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        answer_build_secret(
            job,
            question_id=QID,
            value=SECRET_VALUE,
            user=user,
            base_url="https://api.futureagi.test",
        )

    assert seen_atomic_states == [False]
    assert exc_info.value.code == "build_still_stopping"
    assert exc_info.value.status_code == 409
    assert exc_info.value.retryable is True
    start.assert_not_called()

"""Exit-76 parking, resume_parked_build, stopping guard, and 7-day expiry tests (PLAT-3 §6.3, §6.4, §6.9)."""

from __future__ import annotations

import io
import json
import os
import subprocess
import tarfile
from datetime import timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessJob,
)
from simulate.services.harness_build_questions import (
    answer_build_question,
    expire_parked_builds,
    open_warm_question,
)
from simulate.services.harness_build_retry import (
    resumable_parked_build,
    resume_parked_build,
    resume_point,
    retryable,
)
from simulate.services.harness_failure_attribution import Attribution, public_failure
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    prepare_dispatch_payload,
)

pytestmark = pytest.mark.django_db

RUNNING = "simulate.temporal.client.hosted_harness_gateway_workflow_running"
START = "simulate.temporal.client.start_hosted_harness_gateway_workflow"


def _authoring_tarball() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        body = b'{"scenarios": []}'
        info = tarfile.TarInfo(name="world.json")
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


class _FakeParkSandbox:
    def __init__(self, tarball: bytes):
        self.id = "sbx-park-1"
        self.tarball = tarball
        self.process = self
        self.fs = self
        self.exec_commands: list[str] = []

    def exec(self, command: str, timeout: int = 180):
        self.exec_commands.append(command)
        return SimpleNamespace(exit_code=0, result="")

    def download_file(self, path: str, _timeout: int = 300) -> bytes:
        assert path == "/tmp/parked-build.tar.gz"
        return self.tarball


class _FakeParkClient:
    name = "e2b"

    def __init__(self, sandbox: _FakeParkSandbox):
        self.sandbox = sandbox
        self.deleted: list[str] = []
        self.renewed: list[int] = []

    def get(self, _ref: str, **_kwargs):
        return self.sandbox

    def delete(self, sandbox, **_kwargs) -> bool:
        self.deleted.append(sandbox.id)
        return True

    def renew_ttl(self, _sandbox, ttl_seconds: int) -> None:
        self.renewed.append(ttl_seconds)


def _make_running_job_and_attempt(organization, workspace, *, with_capability=True):
    now = timezone.now()
    metadata = (
        {"input_requests": {"version": 1, "warm_seconds": 600}}
        if with_capability
        else {}
    )
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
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
            "source": {"kind": "github", "repository": "acme/bot"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "retry": {
                "max_infrastructure_attempts": 3,
                "initial_backoff_seconds": 5,
                "max_backoff_seconds": 60,
            },
            "metadata": metadata,
        },
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=now + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-park-1",
    )
    return job, attempt


def _open_sample_question(job, attempt, sandbox, client):
    question = {
        "schema_version": 2,
        "source": "build",
        "kind": "build_question",
        "question_id": "q_0123456789abcdef",
        "type": "choose_entrypoint",
        "subject": "entrypoint",
        "secret": False,
        "multi": False,
        "options": ["agent/a.py", "agent/b.py"],
        "options_only": True,
        "evidence": [],
        "title": "Which file starts your agent?",
        "body": "We found more than one way to start it.",
        "primary_label": "Continue",
        "warm_until": None,
        "parked": False,
        "expires_at": None,
    }
    open_warm_question(job, attempt, question, sandbox, sandbox_provider=client)
    return question


def test_exit_76_with_open_question_packs_stores_deletes_and_parks(
    organization, workspace, user, settings, monkeypatch
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_BUILD_PARK_TTL_DAYS = 7

    job, attempt = _make_running_job_and_attempt(organization, workspace)
    tarball = _authoring_tarball()
    sandbox = _FakeParkSandbox(tarball)
    client = _FakeParkClient(sandbox)
    _open_sample_question(job, attempt, sandbox, client)

    stored_calls: list[tuple[bytes, bool]] = []

    def _fake_store(target_job, body, *, advance_lifecycle=True):
        stored_calls.append((body, advance_lifecycle))
        meta = dict(target_job.payload.get("metadata") or {})
        meta["authoring_object_key"] = "harness-authoring/test/abc.tar.gz"
        target_job.payload = {**target_job.payload, "metadata": meta}
        target_job.save(update_fields=["payload", "updated_at"])
        return meta["authoring_object_key"]

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        _fake_store,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )

    result_job = gateway.reconcile_completed(attempt)

    assert len(stored_calls) == 1
    assert stored_calls[0][1] is False  # advance_lifecycle=False
    assert client.deleted == ["sbx-park-1"]

    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None
    assert attempt.failure_attribution is None

    result_job.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.PARKED
    assert result_job.current_stage == HostedHarnessJob.State.PARKED
    assert resume_point(result_job) == "checks"
    assert retryable(result_job) is False
    assert resumable_parked_build(result_job) is True

    parked_meta = result_job.payload["metadata"]["build_parked"]
    assert parked_meta["question_id"] == "q_0123456789abcdef"
    assert parked_meta["attempt_number"] == 1
    assert parked_meta["expires_at"] is not None

    conv = HostedHarnessConversation.no_workspace_objects.get(job=result_job)
    assert conv.blocking_input is not None
    assert conv.blocking_input["parked"] is True
    assert conv.blocking_input["warm_until"] is None
    assert conv.blocking_input["expires_at"] == parked_meta["expires_at"]

    # Answering while parked resumes with resume_point="checks" and build_inputs in job.json.
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_wf,
    ):
        answer_build_question(
            conv,
            question_id="q_0123456789abcdef",
            value="agent/b.py",
            user=user,
            base_url="https://api.futureagi.test",
        )
        assert start_wf.called

    result_job.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.QUEUED
    assert result_job.payload["metadata"]["resume_point"] == "checks"
    dispatched = prepare_dispatch_payload(result_job.payload, {}, job=result_job)
    assert dispatched["metadata"]["build_inputs"]["q_0123456789abcdef"] == {
        "type": "choose_entrypoint",
        "subject": "entrypoint",
        "value": "agent/b.py",
        "secret_ref_alias": None,
    }


def test_exit_76_without_admitted_question_is_platform_internal_never_parked(
    organization, workspace, settings, monkeypatch
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True

    job, attempt = _make_running_job_and_attempt(organization, workspace)
    sandbox = _FakeParkSandbox(_authoring_tarball())
    client = _FakeParkClient(sandbox)
    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client

    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "forged exit", "process_logs": ""},
    )
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )

    with patch("tfc.logging.sentry.capture_message"):
        result_job = gateway.reconcile_completed(attempt)

    attempt.refresh_from_db()
    result_job.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.FAILED
    assert result_job.state != HostedHarnessJob.State.PARKED
    assert attempt.failure_attribution == Attribution.PLATFORM_INTERNAL
    assert attempt.terminal_failure["code"] == "unexpected_exit_76"
    assert attempt.terminal_failure["evidence_source"] == "guest"
    assert attempt.incident_ref and attempt.incident_ref.startswith("HX-")
    pf = public_failure(result_job)
    assert pf is not None
    assert pf["attribution"] == "platform_internal"
    assert pf["charge_waived"] is False


def test_resume_blocked_while_parked_attempt_stopping(organization, workspace):
    job, attempt = _make_running_job_and_attempt(organization, workspace)
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["authoring_object_key"] = "harness-authoring/k.tar.gz"
    job.payload["metadata"]["build_parked"] = {
        "question_id": "q_0123456789abcdef",
        "parked_at": timezone.now().isoformat(),
        "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        "attempt_number": attempt.attempt_number,
    }
    job.save(update_fields=["state", "current_stage", "payload", "updated_at"])

    # cleanup_verified_at is still None -> resume MUST be refused with 409, even once
    # the gateway workflow has returned.
    assert attempt.cleanup_verified_at is None
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        resume_parked_build(job, base_url="https://api.futureagi.test")
    assert exc_info.value.code == "build_still_stopping"
    assert exc_info.value.status_code == 409
    start.assert_not_called()


def test_expire_parked_builds_fails_with_question_unanswered(
    organization, workspace, settings
):
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    job, attempt = _make_running_job_and_attempt(organization, workspace)
    now = timezone.now()
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["build_parked"] = {
        "question_id": "q_0123456789abcdef",
        "parked_at": (now - timedelta(days=8)).isoformat(),
        "expires_at": (now - timedelta(hours=1)).isoformat(),
        "attempt_number": 1,
    }
    job.save(update_fields=["state", "current_stage", "payload", "updated_at"])
    conv = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        state=HostedHarnessConversation.State.WAITING_FOR_USER,
        blocking_input={
            "schema_version": 2,
            "source": "build",
            "kind": "build_question",
            "question_id": "q_0123456789abcdef",
            "parked": True,
        },
    )

    expired = expire_parked_builds(now=now)
    assert expired == 1

    job.refresh_from_db()
    conv.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED
    assert conv.blocking_input is None

    pf = public_failure(job)
    assert pf is not None
    assert pf["attribution"] == "user_actionable"
    assert pf["code"] == "question_unanswered"
    assert "7 days" in pf["message"]


def test_parked_expiry_task_registered_in_temporal_schedule():
    from simulate.tasks import hosted_harness_parked as parked_tasks
    from tfc.temporal.common import registry
    from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

    assert "simulate.tasks.hosted_harness_parked" in registry.TEMPORAL_ACTIVITY_MODULES
    assert hasattr(parked_tasks, "expire_parked_hosted_harness_builds")
    schedules = [
        s
        for s in SIMULATE_SCHEDULES
        if s.activity_name == "expire_parked_hosted_harness_builds"
    ]
    assert len(schedules) == 1


def test_cancel_during_exit_76_settles_canceled_not_failed(
    organization, workspace, settings, monkeypatch
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job, attempt = _make_running_job_and_attempt(organization, workspace)
    sandbox = _FakeParkSandbox(_authoring_tarball())
    client = _FakeParkClient(sandbox)
    _open_sample_question(job, attempt, sandbox, client)

    job.cancel_requested_at = timezone.now()
    job.cancel_reason = "user_canceled"
    job.save(update_fields=["cancel_requested_at", "cancel_reason"])

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )

    result_job = gateway.reconcile_completed(attempt)
    result_job.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.CANCELED
    assert result_job.failure is None


def test_cancel_parked_build_clears_blocking_input(organization, workspace):
    from simulate.services.hosted_harness import request_cancellation

    job, attempt = _make_running_job_and_attempt(organization, workspace)
    attempt.cleanup_verified_at = timezone.now()
    attempt.save(update_fields=["cleanup_verified_at"])
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["build_parked"] = {
        "question_id": "q_0123456789abcdef",
        "parked_at": timezone.now().isoformat(),
        "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        "attempt_number": 1,
    }
    job.save(update_fields=["state", "current_stage", "payload"])
    conv = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        state=HostedHarnessConversation.State.WAITING_FOR_USER,
        blocking_input={
            "schema_version": 2,
            "source": "build",
            "kind": "build_question",
            "question_id": "q_0123456789abcdef",
            "parked": True,
        },
    )

    canceled = request_cancellation(job, "user_canceled")
    conv.refresh_from_db()
    assert canceled.state == HostedHarnessJob.State.CANCELED
    assert "build_parked" not in canceled.payload["metadata"]
    assert conv.blocking_input is None


def test_failed_resume_restores_parked_state_and_blocking_input(
    organization, workspace, user
):
    job, attempt = _make_running_job_and_attempt(organization, workspace)
    attempt.cleanup_verified_at = timezone.now()
    attempt.save(update_fields=["cleanup_verified_at"])
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["authoring_object_key"] = "harness-authoring/k.tar.gz"
    job.payload["metadata"]["build_questions"] = {
        "q_0123456789abcdef": {
            "question_id": "q_0123456789abcdef",
            "type": "choose_entrypoint",
            "subject": "entrypoint",
            "secret": False,
            "multi": False,
            "options": ["agent/a.py", "agent/b.py"],
            "options_only": True,
        }
    }
    job.payload["metadata"]["build_parked"] = {
        "question_id": "q_0123456789abcdef",
        "parked_at": timezone.now().isoformat(),
        "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        "attempt_number": 1,
    }
    job.save(update_fields=["state", "current_stage", "payload"])
    conv = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        state=HostedHarnessConversation.State.WAITING_FOR_USER,
        blocking_input={
            "schema_version": 2,
            "source": "build",
            "kind": "build_question",
            "question_id": "q_0123456789abcdef",
            "parked": True,
        },
    )

    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow",
            side_effect=RuntimeError("temporal down"),
        ),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            answer_build_question(
                conv,
                question_id="q_0123456789abcdef",
                value="agent/a.py",
                user=user,
                base_url="https://api.futureagi.test",
            )
    assert exc_info.value.code == "scheduler_unavailable"
    assert exc_info.value.status_code == 503

    job.refresh_from_db()
    conv.refresh_from_db()
    assert job.state == HostedHarnessJob.State.PARKED
    assert "q_0123456789abcdef" not in (
        job.payload["metadata"].get("build_inputs") or {}
    )
    assert conv.blocking_input is not None
    assert conv.blocking_input["question_id"] == "q_0123456789abcdef"


def _parked_build_with_open_question(organization, workspace):
    """A build parked on an open question, its attempt's sandbox cleanup verified."""
    job, attempt = _make_running_job_and_attempt(organization, workspace)
    attempt.cleanup_verified_at = timezone.now()
    attempt.save(update_fields=["cleanup_verified_at"])
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["authoring_object_key"] = "harness-authoring/k.tar.gz"
    job.payload["metadata"]["build_questions"] = {
        "q_0123456789abcdef": {
            "question_id": "q_0123456789abcdef",
            "type": "choose_entrypoint",
            "subject": "entrypoint",
            "secret": False,
            "multi": False,
            "options": ["agent/a.py", "agent/b.py"],
            "options_only": True,
        }
    }
    job.payload["metadata"]["build_parked"] = {
        "question_id": "q_0123456789abcdef",
        "parked_at": timezone.now().isoformat(),
        "expires_at": (timezone.now() + timedelta(days=7)).isoformat(),
        "attempt_number": 1,
    }
    job.save(update_fields=["state", "current_stage", "payload"])
    conv = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        state=HostedHarnessConversation.State.WAITING_FOR_USER,
        blocking_input={
            "schema_version": 2,
            "source": "build",
            "kind": "build_question",
            "question_id": "q_0123456789abcdef",
            "parked": True,
        },
    )
    return job, attempt, conv


@pytest.mark.parametrize(
    ("lookup", "status", "code"),
    [
        ({"return_value": True}, 409, "build_still_stopping"),
        (
            {"side_effect": RuntimeError("temporal down")},
            503,
            "scheduler_unavailable",
        ),
        ({"return_value": False}, None, None),
    ],
)
def test_parked_answer_waits_for_previous_gateway_workflow(
    organization, workspace, user, lookup, status, code
):
    # The parked attempt's cleanup is verified, but its gateway workflow may still
    # be returning: starting the same workflow id then would attach to that run and
    # launch nothing.
    job, _attempt, conv = _parked_build_with_open_question(organization, workspace)
    messages_before = conv.messages.count()
    sequence_before = conv.next_message_sequence
    attempts_before = HostedHarnessAttempt.objects.filter(job=job).count()

    with patch(RUNNING, **lookup) as running, patch(START) as start:
        if code is None:
            answer_build_question(
                conv,
                question_id="q_0123456789abcdef",
                value="agent/b.py",
                user=user,
                base_url="https://api.futureagi.test",
            )
        else:
            with pytest.raises(HostedHarnessError) as exc_info:
                answer_build_question(
                    conv,
                    question_id="q_0123456789abcdef",
                    value="agent/b.py",
                    user=user,
                    base_url="https://api.futureagi.test",
                )

    running.assert_called_with(str(job.id))
    job.refresh_from_db()
    conv.refresh_from_db()
    assert HostedHarnessAttempt.objects.filter(job=job).count() == attempts_before
    if code is None:
        # The workflow has returned: the answer is kept and the build resumes.
        start.assert_called_once()
        assert start.call_args.args[0] == str(job.id)
        assert job.state == HostedHarnessJob.State.QUEUED
        assert "build_parked" not in job.payload["metadata"]
        assert job.payload["metadata"]["resume_point"] == "checks"
        assert (
            job.payload["metadata"]["build_inputs"]["q_0123456789abcdef"]["value"]
            == "agent/b.py"
        )
        assert conv.blocking_input is None
        return

    # Refused before anything is written: the build stays parked on its open question.
    assert exc_info.value.code == code
    assert exc_info.value.status_code == status
    if status == 503:
        assert exc_info.value.retryable is True
    running.assert_called_once_with(str(job.id))
    start.assert_not_called()
    assert job.state == HostedHarnessJob.State.PARKED
    assert job.current_stage == HostedHarnessJob.State.PARKED
    assert (
        job.payload["metadata"]["build_parked"]["question_id"] == "q_0123456789abcdef"
    )
    assert "resume_point" not in job.payload["metadata"]
    assert "q_0123456789abcdef" not in (
        job.payload["metadata"].get("build_inputs") or {}
    )
    assert conv.messages.count() == messages_before
    assert conv.next_message_sequence == sequence_before
    assert conv.state == HostedHarnessConversation.State.WAITING_FOR_USER
    assert conv.blocking_input["question_id"] == "q_0123456789abcdef"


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
def test_resume_parked_build_refuses_while_previous_gateway_workflow_returns(
    organization, workspace, lookup, status, code
):
    job, _attempt, conv = _parked_build_with_open_question(organization, workspace)
    attempts_before = HostedHarnessAttempt.objects.filter(job=job).count()

    with (
        patch(RUNNING, **lookup) as running,
        patch(START) as start,
        pytest.raises(HostedHarnessError) as exc_info,
    ):
        resume_parked_build(job, base_url="https://api.futureagi.test")

    assert exc_info.value.code == code
    assert exc_info.value.status_code == status
    if status == 503:
        assert exc_info.value.retryable is True
    running.assert_called_once_with(str(job.id))
    start.assert_not_called()
    job.refresh_from_db()
    conv.refresh_from_db()
    assert job.state == HostedHarnessJob.State.PARKED
    assert job.current_stage == HostedHarnessJob.State.PARKED
    assert (
        job.payload["metadata"]["build_parked"]["question_id"] == "q_0123456789abcdef"
    )
    assert "resume_point" not in job.payload["metadata"]
    assert HostedHarnessAttempt.objects.filter(job=job).count() == attempts_before
    assert conv.state == HostedHarnessConversation.State.WAITING_FOR_USER
    assert conv.blocking_input["question_id"] == "q_0123456789abcdef"


def test_cancel_during_exit_76_pack_and_during_sandbox_delete_both_settle_canceled(
    organization, workspace, settings, monkeypatch
):
    from simulate.services.hosted_harness import request_cancellation

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True

    # Window A: Stop lands while packing/downloading before park_build_for_input runs.
    job_a, attempt_a = _make_running_job_and_attempt(organization, workspace)
    sandbox_a = _FakeParkSandbox(_authoring_tarball())
    client_a = _FakeParkClient(sandbox_a)
    _open_sample_question(job_a, attempt_a, sandbox_a, client_a)

    def _store_with_mid_pack_cancel(target_job, body, *, advance_lifecycle=True):
        request_cancellation(target_job, "user_canceled")
        return "harness-authoring/test/a.tar.gz"

    gateway_a = HostedHarnessGateway(require_provider=False)
    gateway_a.client = client_a
    monkeypatch.setattr(
        gateway_a,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway_a, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        _store_with_mid_pack_cancel,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )

    res_a = gateway_a.reconcile_completed(attempt_a)
    res_a.refresh_from_db()
    assert res_a.state == HostedHarnessJob.State.CANCELED
    assert res_a.failure is None

    # Window B: Stop lands AFTER park_build_for_input commits, BEFORE sandbox delete finishes.
    job_b, attempt_b = _make_running_job_and_attempt(organization, workspace)
    sandbox_b = _FakeParkSandbox(_authoring_tarball())

    class _CancelMidDeleteClient(_FakeParkClient):
        def delete(self, sandbox, **_kwargs) -> bool:
            request_cancellation(job_b, "user_canceled")
            return super().delete(sandbox, **_kwargs)

    client_b = _CancelMidDeleteClient(sandbox_b)
    _open_sample_question(job_b, attempt_b, sandbox_b, client_b)

    def _store_b(target_job, body, *, advance_lifecycle=True):
        meta = dict(target_job.payload.get("metadata") or {})
        meta["authoring_object_key"] = "harness-authoring/test/b.tar.gz"
        target_job.payload = {**target_job.payload, "metadata": meta}
        target_job.save(update_fields=["payload", "updated_at"])
        return meta["authoring_object_key"]

    gateway_b = HostedHarnessGateway(require_provider=False)
    gateway_b.client = client_b
    monkeypatch.setattr(
        gateway_b,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway_b, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        _store_b,
    )

    res_b = gateway_b.reconcile_completed(attempt_b)
    res_b.refresh_from_db()
    assert res_b.state == HostedHarnessJob.State.CANCELED
    assert res_b.failure is None

    # Window B2: Stop lands IMMEDIATELY after park_build_for_input returns, before _delete_and_record.
    job_c, attempt_c = _make_running_job_and_attempt(organization, workspace)
    sandbox_c = _FakeParkSandbox(_authoring_tarball())
    client_c = _FakeParkClient(sandbox_c)
    _open_sample_question(job_c, attempt_c, sandbox_c, client_c)

    from simulate.services import harness_build_questions as qmod

    real_park = qmod.park_build_for_input

    def _park_then_immediate_cancel(target_job, target_attempt, target_sandbox=None):
        parked = real_park(target_job, target_attempt, target_sandbox)
        request_cancellation(parked, "user_canceled")
        return parked

    gateway_c = HostedHarnessGateway(require_provider=False)
    gateway_c.client = client_c
    monkeypatch.setattr(
        gateway_c,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway_c, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(qmod, "park_build_for_input", _park_then_immediate_cancel)

    res_c = gateway_c.reconcile_completed(attempt_c)
    res_c.refresh_from_db()
    assert res_c.state == HostedHarnessJob.State.CANCELED
    assert res_c.failure is None


def test_failed_exit_76_auto_resume_clears_stale_answer_so_user_can_retry(
    organization, workspace, user, settings, monkeypatch
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job, attempt = _make_running_job_and_attempt(organization, workspace)
    sandbox = _FakeParkSandbox(_authoring_tarball())
    client = _FakeParkClient(sandbox)
    _open_sample_question(job, attempt, sandbox, client)

    # Simulate an answer that raced in right before exit 76.
    meta = dict(job.payload["metadata"])
    meta["build_inputs"] = {
        "q_0123456789abcdef": {
            "type": "choose_entrypoint",
            "subject": "entrypoint",
            "value": "agent/a.py",
            "secret_ref_alias": None,
        }
    }
    job.payload = {**job.payload, "metadata": meta}
    job.save(update_fields=["payload"])

    def _store(target_job, body, *, advance_lifecycle=True):
        m = dict(target_job.payload.get("metadata") or {})
        m["authoring_object_key"] = "harness-authoring/test/r.tar.gz"
        target_job.payload = {**target_job.payload, "metadata": m}
        target_job.save(update_fields=["payload", "updated_at"])
        return m["authoring_object_key"]

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        _store,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )

    with patch(
        "simulate.temporal.client.start_hosted_harness_gateway_workflow",
        side_effect=RuntimeError("temporal down"),
    ):
        result_job = gateway.reconcile_completed(attempt)

    result_job.refresh_from_db()
    conv = HostedHarnessConversation.no_workspace_objects.get(job=result_job)
    assert result_job.state == HostedHarnessJob.State.PARKED
    assert "q_0123456789abcdef" not in (
        result_job.payload["metadata"].get("build_inputs") or {}
    )
    assert conv.blocking_input is not None

    # User can now cleanly retry answering the parked question.
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_wf,
    ):
        answer_build_question(
            conv,
            question_id="q_0123456789abcdef",
            value="agent/b.py",
            user=user,
            base_url="https://api.futureagi.test",
        )
        assert start_wf.called
    result_job.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.QUEUED


def test_exit_76_auto_resume_from_its_own_workflow_never_asks_temporal(
    organization, workspace, settings, monkeypatch
):
    # The poll activity resumes from inside the build's own gateway workflow, which is
    # the one running, so it never asks whether that workflow has returned.
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_PUBLIC_BASE_URL = "https://api.futureagi.test"
    job, attempt = _make_running_job_and_attempt(organization, workspace)
    sandbox = _FakeParkSandbox(_authoring_tarball())
    client = _FakeParkClient(sandbox)
    _open_sample_question(job, attempt, sandbox, client)

    # An answer that landed right before exit 76.
    meta = dict(job.payload["metadata"])
    meta["build_inputs"] = {
        "q_0123456789abcdef": {
            "type": "choose_entrypoint",
            "subject": "entrypoint",
            "value": "agent/a.py",
            "secret_ref_alias": None,
        }
    }
    job.payload = {**job.payload, "metadata": meta}
    job.save(update_fields=["payload"])

    def _store(target_job, body, *, advance_lifecycle=True):
        m = dict(target_job.payload.get("metadata") or {})
        m["authoring_object_key"] = "harness-authoring/test/own.tar.gz"
        target_job.payload = {**target_job.payload, "metadata": m}
        target_job.save(update_fields=["payload", "updated_at"])
        return m["authoring_object_key"]

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    monkeypatch.setattr(
        gateway,
        "inspect",
        lambda _attempt: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        _store,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )
    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring",
        lambda _org: None,
    )

    # Were it asked, the running workflow would refuse the resume and drop the answer.
    with patch(RUNNING, return_value=True) as running, patch(START) as start:
        result_job = gateway.reconcile_completed(attempt)

    running.assert_not_called()
    start.assert_called_once()
    assert start.call_args.args[0] == str(job.id)
    result_job.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.QUEUED
    assert "build_parked" not in result_job.payload["metadata"]
    assert (
        result_job.payload["metadata"]["build_inputs"]["q_0123456789abcdef"]["value"]
        == "agent/a.py"
    )


class _LaunchFakeFS:
    def __init__(self) -> None:
        self.uploads: dict[str, bytes] = {}

    def upload_file(self, content: bytes, path: str) -> None:
        self.uploads[path] = content


class _LaunchFakeProcess:
    def __init__(self) -> None:
        self.sessions: list[str] = []
        self.exec_calls: list[str] = []
        self.session_request = None

    def exec(self, command: str, timeout: int = 120):
        self.exec_calls.append(command)
        return SimpleNamespace(exit_code=0, result="")

    def create_session(self, session_id: str) -> None:
        self.sessions.append(session_id)

    def execute_session_command(self, _session_id: str, request):
        self.session_request = request
        return SimpleNamespace(cmd_id="cmd-resume-1")


class _LaunchFakeSandbox:
    def __init__(self) -> None:
        self.id = "sbx-resume-1"
        self.fs = _LaunchFakeFS()
        self.process = _LaunchFakeProcess()


class _LaunchFakeClient:
    name = "e2b"
    runtime_name = "alk-hosted-v1"
    runtime_digest = "sha256:" + "a" * 64
    max_egress_domains = 20
    create_timeout_seconds = 300
    supports_adjustments = True

    def __init__(self) -> None:
        self.sandbox = _LaunchFakeSandbox()

    def create(self, _params, **_kwargs):
        return self.sandbox

    def renew_ttl(self, _sandbox, _ttl_seconds: int) -> None:
        return None

    def get(self, _ref: str, **_kwargs):
        return self.sandbox

    def delete(self, _sandbox, **_kwargs) -> bool:
        return True


def _authoring_tarball_with_contract(*, include_finished: bool = True) -> bytes:
    buf = io.BytesIO()
    files: dict[str, bytes] = {
        "contract.json": b'{"agent":{"name":"demo"},"modality":"chat"}\n',
        "scenarios.json": b'[{"key":"s1"}]\n',
    }
    if include_finished:
        files[".futureagi-build-finished.json"] = b"{}\n"
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for name, body in files.items():
            info = tarfile.TarInfo(name=name)
            info.size = len(body)
            tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


def _make_launch_job(
    organization,
    workspace,
    *,
    resume_point_value: str | None = "checks",
    simulation_only: bool = False,
) -> HostedHarnessJob:
    now = timezone.now()
    metadata: dict[str, object] = {
        "generic_harness_v1": True,
        "authoring_object_key": "harness-authoring/test/parked.tar.gz",
        "build_inputs": {
            "q_0123456789abcdef": {
                "type": "supply_missing_env_var",
                "subject": "STRIPE_API_KEY",
                "value": None,
                "secret_ref_alias": "STRIPE_API_KEY",
            }
        },
    }
    if resume_point_value is not None:
        metadata["resume_point"] = resume_point_value
    if simulation_only:
        metadata["simulation_only"] = True
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.QUEUED,
        current_stage="queued",
        current_attempt_number=1 if resume_point_value == "checks" else 0,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        scenario_count=1,
        payload={
            "source": {
                "kind": "remote",
                "endpoint": "https://agent.example.com",
                "visibility": "public",
            },
            "agent": {"connector": "chat", "secret_refs": {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "security": {"allowed_egress_domains": []},
            "retry": {
                "max_infrastructure_attempts": 3,
                "initial_backoff_seconds": 5,
                "max_backoff_seconds": 60,
            },
            "metadata": metadata,
        },
    )
    if resume_point_value == "checks":
        HostedHarnessAttempt.objects.create(
            job=job,
            attempt_number=1,
            token_hash="t" * 64,
            fence_hash="f" * 64,
            expires_at=now + timedelta(minutes=10),
            state=HostedHarnessAttempt.State.COMPLETED,
            terminal_stage="completed",
            cleanup_verified_at=now,
            provider_ref="sbx-parked-1",
        )
    return job


def _run_shell_with_stub_python(
    command: str, authoring_dir: Path, tmp_path: Path, *, python_exit: int = 0
) -> tuple[int, str]:
    """Execute the generated POSIX sh authoring step against a temporary authoring dir."""
    stub_dir = tmp_path / f"bin-{uuid4().hex[:8]}"
    stub_dir.mkdir(parents=True, exist_ok=True)
    log_path = tmp_path / f"py-{uuid4().hex[:8]}.log"
    stub = stub_dir / "python"
    stub.write_text(
        f"#!/bin/sh\nprintf '%s\\n' \"$*\" >> {log_path}\nexit {python_exit}\n",
        encoding="utf-8",
    )
    stub.chmod(0o755)
    rewritten = command.replace("/work/authoring", str(authoring_dir))
    env = {**os.environ, "PATH": f"{stub_dir}:{os.environ.get('PATH', '')}"}
    proc = subprocess.run(
        ["sh", "-c", rewritten],
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )
    recorded = log_path.read_text(encoding="utf-8") if log_path.exists() else ""
    return proc.returncode, recorded


def test_parked_build_resume_launch_runs_authoring_entrypoint_despite_existing_contract(
    organization, workspace, settings, monkeypatch, tmp_path
):
    from simulate.services.harness_capacity import SandboxCapacity

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.ALK_HOSTED_BUILDER_SESSION = True
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False

    job = _make_launch_job(
        organization, workspace, resume_point_value="checks", simulation_only=False
    )
    archive = _authoring_tarball_with_contract(include_finished=True)
    client = _LaunchFakeClient()
    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client

    ask_builder_calls: list[object] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._authoring_archive_for",
        lambda _job: archive,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {"ALK_HARNESS": "vertex-gemini"},
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._ask_harness_to_build",
        lambda *args, **kwargs: ask_builder_calls.append((args, kwargs)),
    )

    selected_capacity = SandboxCapacity(
        "alk-hosted-v1", 4, 8192, 20, 1, snapshot_digest="sha256:" + "a" * 64
    )
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    assert "/work/authoring.tar.gz" in client.sandbox.fs.uploads
    assert ask_builder_calls == []

    dispatched = json.loads(client.sandbox.fs.uploads["/work/job.json"])
    assert dispatched["metadata"]["input_requests"]["version"] == 1
    assert "q_0123456789abcdef" in dispatched["metadata"]["build_inputs"]

    request = client.sandbox.process.session_request
    assert request is not None
    step0 = request.steps[0]
    assert step0.harness is True
    assert not step0.command.startswith("if [ ! -f /work/authoring/contract.json ]")
    assert "[ ! -f /work/authoring/runtime-validation.json ]" in step0.command
    assert "python -m fi.alk.harness.hosted_authoring_entrypoint " in step0.command
    assert any(
        "bundle_author_v2" in s.command and not s.harness for s in request.steps[1:-1]
    )
    assert request.steps[-1].harness is True
    assert request.steps[-1].command.startswith(
        "python -m fi.alk.harness.hosted_entrypoint "
    )

    # State A: parked builder attempt (contract.json + scenarios.json + .futureagi-build-finished.json,
    # NO runtime-validation.json) MUST invoke hosted_authoring_entrypoint --await-harness and
    # preserve both exit 0 and exit 76 (2nd build question).
    dir_a = tmp_path / "state-a"
    dir_a.mkdir()
    (dir_a / "contract.json").write_text('{"modality":"chat"}\n', encoding="utf-8")
    (dir_a / "scenarios.json").write_text("[]\n", encoding="utf-8")
    (dir_a / ".futureagi-build-finished.json").write_text("{}\n", encoding="utf-8")
    (dir_a / "failure.json").write_text('{"stale":true}\n', encoding="utf-8")

    rc0, log0 = _run_shell_with_stub_python(
        step0.command, dir_a, tmp_path, python_exit=0
    )
    assert rc0 == 0
    assert "fi.alk.harness.hosted_authoring_entrypoint" in log0
    assert "--await-harness" in log0
    assert not (dir_a / "failure.json").exists()

    rc76, log76 = _run_shell_with_stub_python(
        step0.command, dir_a, tmp_path, python_exit=76
    )
    assert rc76 == 76
    assert "fi.alk.harness.hosted_authoring_entrypoint" in log76

    # State B: parked non-builder _auto attempt (contract.json + scenarios.json, no finished marker)
    # creates .futureagi-build-finished.json and runs hosted_authoring_entrypoint --await-harness.
    dir_b = tmp_path / "state-b"
    dir_b.mkdir()
    (dir_b / "contract.json").write_text('{"modality":"chat"}\n', encoding="utf-8")
    (dir_b / "scenarios.json").write_text("[]\n", encoding="utf-8")

    rc_b, log_b = _run_shell_with_stub_python(
        step0.command, dir_b, tmp_path, python_exit=0
    )
    assert rc_b == 0
    assert (dir_b / ".futureagi-build-finished.json").is_file()
    assert "--await-harness" in log_b

    # State C: partial authoring before scenarios existed clears the dir and runs --adjustments.
    dir_c = tmp_path / "state-c"
    dir_c.mkdir()
    (dir_c / "contract.json").write_text('{"modality":"chat"}\n', encoding="utf-8")

    rc_c, log_c = _run_shell_with_stub_python(
        step0.command, dir_c, tmp_path, python_exit=0
    )
    assert rc_c == 0
    assert not (dir_c / "contract.json").exists()
    assert "--adjustments" in log_c
    assert "--await-harness" not in log_c

    # State D: already certified (runtime-validation.json exists) skips authoring cleanly.
    dir_d = tmp_path / "state-d"
    dir_d.mkdir()
    (dir_d / "contract.json").write_text('{"modality":"chat"}\n', encoding="utf-8")
    (dir_d / "runtime-validation.json").write_text(
        '{"status":"passed"}\n', encoding="utf-8"
    )

    rc_d, log_d = _run_shell_with_stub_python(
        step0.command, dir_d, tmp_path, python_exit=0
    )
    assert rc_d == 0
    assert log_d == ""


def test_simulation_only_launch_with_authoring_archive_keeps_contract_skip_guard(
    organization, workspace, settings, monkeypatch
):
    from simulate.services.harness_capacity import SandboxCapacity

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False

    job = _make_launch_job(
        organization, workspace, resume_point_value=None, simulation_only=True
    )
    archive = _authoring_tarball_with_contract(include_finished=True)
    client = _LaunchFakeClient()
    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client

    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._authoring_archive_for",
        lambda _job: archive,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {"ALK_HARNESS": "vertex-gemini"},
    )

    selected_capacity = SandboxCapacity(
        "alk-hosted-v1", 4, 8192, 20, 1, snapshot_digest="sha256:" + "a" * 64
    )
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt = gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert attempt.state == HostedHarnessAttempt.State.RUNNING
    step0 = client.sandbox.process.session_request.steps[0]
    assert step0.harness is True
    assert step0.command.startswith("if [ ! -f /work/authoring/contract.json ]; then ")


def test_retry_after_parked_build_expires_still_runs_authoring_entrypoint(
    organization, workspace, user, settings, monkeypatch
):
    """P1 regression: parking stamps authoring_uncertified so Retry after expiry/Stop
    (which does not set resume_point) still runs hosted_authoring_entrypoint instead
    of skipping on contract.json and failing with certification_missing."""
    from simulate.services.harness_build_retry import retry_failed_build
    from simulate.services.harness_capacity import SandboxCapacity

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    settings.HARNESS_BUILD_PARK_TTL_DAYS = 7
    settings.ALK_HOSTED_BASE_EGRESS_DOMAINS = ["ingest.example.com"]
    settings.ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS = 3600
    settings.ALK_HOSTED_SANDBOX_TTL_SECONDS = 7200
    settings.ALK_HOSTED_EGRESS_UNRESTRICTED = False

    job, attempt = _make_running_job_and_attempt(organization, workspace)
    job.payload["source"] = {
        "kind": "remote",
        "endpoint": "https://agent.example.com",
        "visibility": "public",
    }
    job.payload["security"] = {"allowed_egress_domains": []}
    job.save(update_fields=["payload"])

    tarball = _authoring_tarball_with_contract(include_finished=True)
    park_sandbox = _FakeParkSandbox(tarball)
    park_client = _FakeParkClient(park_sandbox)
    _open_sample_question(job, attempt, park_sandbox, park_client)

    def _fake_store(target_job, body, *, advance_lifecycle=True):
        meta = dict(target_job.payload.get("metadata") or {})
        meta["authoring_object_key"] = "harness-authoring/test/parked-expired.tar.gz"
        target_job.payload = {**target_job.payload, "metadata": meta}
        target_job.save(update_fields=["payload", "updated_at"])
        return meta["authoring_object_key"]

    park_gw = HostedHarnessGateway(require_provider=False)
    park_gw.client = park_client
    monkeypatch.setattr(
        park_gw,
        "inspect",
        lambda _a: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(park_gw, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        _fake_store,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )

    parked_job = park_gw.reconcile_completed(attempt)
    parked_job.refresh_from_db()
    assert parked_job.state == HostedHarnessJob.State.PARKED
    assert parked_job.payload["metadata"].get("authoring_uncertified") is True
    assert "resume_point" not in parked_job.payload["metadata"]

    # Expire the parked build -> FAILED (retryable), then user clicks Retry.
    future = timezone.now() + timedelta(days=8)
    assert expire_parked_builds(now=future) == 1
    parked_job.refresh_from_db()
    assert parked_job.state == HostedHarnessJob.State.FAILED

    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring",
        lambda _org: None,
    )
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch(
            "simulate.temporal.client.start_hosted_harness_gateway_workflow"
        ) as start_wf,
    ):
        retried_job, point = retry_failed_build(
            parked_job, user=user, base_url="https://platform.example.com"
        )
        assert start_wf.called
    assert point == "checks"
    retried_job.refresh_from_db()
    assert retried_job.state == HostedHarnessJob.State.QUEUED
    assert "resume_point" not in retried_job.payload["metadata"]
    assert retried_job.payload["metadata"].get("authoring_uncertified") is True

    # Launch of retried build MUST still use the runtime-validation.json resume guard!
    launch_client = _LaunchFakeClient()
    launch_gw = HostedHarnessGateway(require_provider=False)
    launch_gw.client = launch_client
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._authoring_archive_for",
        lambda _job: tarball,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._platform_simulator_material",
        lambda: {"ALK_HARNESS": "vertex-gemini"},
    )
    selected_capacity = SandboxCapacity(
        "alk-hosted-v1", 4, 8192, 20, 1, snapshot_digest="sha256:" + "a" * 64
    )
    with patch(
        "simulate.services.harness_capacity.configured_capacity",
        return_value=selected_capacity,
    ):
        attempt2 = launch_gw.launch(
            retried_job, endpoint_base_url="https://platform.example.com"
        )

    assert attempt2.state == HostedHarnessAttempt.State.RUNNING
    step0 = launch_client.sandbox.process.session_request.steps[0]
    assert step0.harness is True
    assert not step0.command.startswith("if [ ! -f /work/authoring/contract.json ]")
    assert "[ ! -f /work/authoring/runtime-validation.json ]" in step0.command
    assert "python -m fi.alk.harness.hosted_authoring_entrypoint " in step0.command


def test_provided_bundle_with_resume_point_does_not_bypass_digest_guard_on_freeze(
    organization, workspace, monkeypatch
):
    """P2 regression: a resumed provided_bundle job whose bundle digest changed must
    never be frozen via resumed_build_freeze before digest verification."""
    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.RUNNING,
        current_stage="validating_environment",
        current_attempt_number=2,
        bundle_digest="sha256:" + "a" * 64,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        scenario_count=1,
        payload={
            "source": {"kind": "github", "repository": "acme/bot"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "metadata": {
                "provided_bundle": True,
                "authoring_object_key": f"hosted-harness/authoring/{organization.id}/job.tar.gz",
                "resume_point": "checks",
                "authoring_uncertified": True,
            },
        },
    )
    attempt = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=2,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=now + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-pb-1",
    )

    files = {
        "/work/bundle/manifest.json": json.dumps(
            {"digest": "sha256:" + "f" * 64}
        ).encode(),
        "/work/authoring/scenarios.json": json.dumps([{"key": "s1"}]).encode(),
        "/work/runtime-validation.json": json.dumps({"status": "passed"}).encode(),
    }

    class _PBSandbox:
        id = "sbx-pb-1"

        def __init__(self):
            self.fs = self
            self.process = self

        def download_file(self, path: str, _timeout: int = 15) -> bytes:
            if path in files:
                return files[path]
            raise FileNotFoundError(path)

        def exec(self, _cmd: str, timeout: int = 15):
            return SimpleNamespace(exit_code=0, result="")

    freeze_calls: list[object] = []
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.freeze_authoring_archive",
        lambda *a, **kw: freeze_calls.append((a, kw)),
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._record_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.harness_versioning.archives.own_key",
        lambda _j, key, _roots: key,
    )

    gw = HostedHarnessGateway(require_provider=False)
    gw._sync_authoring_progress(attempt, _PBSandbox())

    assert freeze_calls == []


def test_reserved_metadata_rejects_client_authoring_uncertified_and_resume_point():
    from rest_framework.exceptions import ValidationError

    from simulate.serializers.harness_job import HarnessJobCreateSerializer

    ser = HarnessJobCreateSerializer()
    for key in ("authoring_uncertified", "resume_point"):
        with pytest.raises(ValidationError):
            ser.validate_metadata({key: True})


def test_p1_8_retry_after_park_expiry_re_admits_same_deterministic_question_id(
    organization, workspace, user, settings, monkeypatch
):
    """P1-8: expire_parked_builds + retry_failed_build clear unanswered build_questions so
    when ALK re-asks the exact same deterministic qid on retry, admit_input_request admits it."""
    import hashlib

    from simulate.services.harness_build_questions import admit_input_request
    from simulate.services.harness_build_retry import retry_failed_build

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_FAILURE_ATTRIBUTION_ENABLED = True
    settings.HARNESS_BUILD_PARK_TTL_DAYS = 7

    job, attempt = _make_running_job_and_attempt(organization, workspace)
    archive_buf = io.BytesIO()
    with tarfile.open(fileobj=archive_buf, mode="w:gz") as tar:
        body = b'import os\nVAL = os.environ["AMAP_API_KEY"]\n'
        info = tarfile.TarInfo(name="source/app/tools.py")
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    src_archive = archive_buf.getvalue()

    qid = "q_" + hashlib.sha256(b"supply_missing_env_var:AMAP_API_KEY").hexdigest()[:16]
    req_bytes = json.dumps(
        {
            "schema_version": 1,
            "question_id": qid,
            "type": "supply_missing_env_var",
            "subject": "AMAP_API_KEY",
            "secret": True,
            "options": [],
            "evidence": [{"path": "app/tools.py", "line": 2}],
            "reason_code": "runtime_env_var_missing",
            "asked_at": 1733900000.0,
        }
    ).encode("utf-8")

    admitted_1 = admit_input_request(job, req_bytes, src_archive)
    assert admitted_1 is not None
    sandbox = _FakeParkSandbox(_authoring_tarball())
    client = _FakeParkClient(sandbox)
    open_warm_question(job, attempt, admitted_1, sandbox, sandbox_provider=client)
    job.refresh_from_db()
    assert qid in job.payload["metadata"]["build_questions"]

    # Park (with sandbox cleanup verified), expire, and Retry.
    attempt.cleanup_verified_at = timezone.now()
    attempt.state = HostedHarnessAttempt.State.COMPLETED
    attempt.save(update_fields=["cleanup_verified_at", "state"])
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.payload["metadata"]["build_parked"] = {
        "question_id": qid,
        "parked_at": timezone.now().isoformat(),
        "expires_at": (timezone.now() - timedelta(minutes=5)).isoformat(),
        "attempt_number": 1,
    }
    job.save(update_fields=["state", "current_stage", "payload"])

    assert expire_parked_builds(now=timezone.now()) == 1
    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.FAILED
    assert qid not in (job.payload["metadata"].get("build_questions") or {})

    monkeypatch.setattr(
        "simulate.services.harness_usage.require_harness_authoring",
        lambda _org: None,
    )
    with (
        patch(
            "simulate.temporal.client.hosted_harness_gateway_workflow_running",
            return_value=False,
        ),
        patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"),
    ):
        retried, _point = retry_failed_build(
            job, user=user, base_url="https://platform.example.com"
        )
    retried.refresh_from_db()
    # ALK re-emits the exact same deterministic qid on retry -> MUST be admitted!
    admitted_2 = admit_input_request(retried, req_bytes, src_archive)
    assert admitted_2 is not None
    assert admitted_2["question_id"] == qid


def test_p1_9_chat_activity_during_warm_window_never_erases_build_question_and_exit_76_parks(
    organization, workspace, settings, monkeypatch
):
    """P1-9: chat _close_open_question / stray chat activity during the warm window must
    NEVER clear an open build question, and exit-76 must still park cleanly."""
    from simulate.services.hosted_harness_conversation import _close_open_question

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_BUILD_FREE_TEXT_BLOCKED = False

    job, attempt = _make_running_job_and_attempt(organization, workspace)
    sandbox = _FakeParkSandbox(_authoring_tarball())
    client = _FakeParkClient(sandbox)
    _open_sample_question(job, attempt, sandbox, client)

    conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
    assert conv.blocking_input["source"] == "build"

    # Normal chat turn completion calling _close_open_question must NOT clear build question!
    assert _close_open_question(conv) is False
    assert conv.blocking_input is not None
    assert conv.blocking_input["source"] == "build"

    # Even if conv.blocking_input were somehow cleared externally, _reconcile_exit_76 still
    # sees the unanswered admitted question in metadata.build_questions and parks cleanly!
    conv.blocking_input = None
    conv.save(update_fields=["blocking_input"])

    def _fake_store(target_job, body, *, advance_lifecycle=True):
        meta = dict(target_job.payload.get("metadata") or {})
        meta["authoring_object_key"] = "harness-authoring/test/p1-9.tar.gz"
        target_job.payload = {**target_job.payload, "metadata": meta}
        target_job.save(update_fields=["payload", "updated_at"])
        return meta["authoring_object_key"]

    gw = HostedHarnessGateway(require_provider=False)
    gw.client = client
    monkeypatch.setattr(
        gw, "inspect", lambda _a: {"exit_code": 76, "logs": "", "process_logs": ""}
    )
    monkeypatch.setattr(gw, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive",
        _fake_store,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
        lambda _id: True,
    )

    result_job = gw.reconcile_completed(attempt)
    result_job.refresh_from_db()
    conv.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.PARKED
    assert conv.blocking_input is not None
    assert conv.blocking_input["source"] == "build"
    assert conv.blocking_input["parked"] is True


def test_exit_76_and_exit_79_coexistence_routes_exclusively(
    organization, workspace, settings, monkeypatch
):
    """Exit 76 routes exclusively to PLAT-3 _reconcile_exit_76 (harness_build_questions),
    while exit 79 routes exclusively to #8481 _try_park_build_for_input with zero overlap."""
    from simulate.services.harness_build_checkpoint import EXIT_NEEDS_INPUT
    from simulate.services.harness_build_questions import EXIT_AWAITING_INPUT

    assert EXIT_AWAITING_INPUT == 76
    assert EXIT_NEEDS_INPUT == 79

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True

    # 1. Exit 76 hits _reconcile_exit_76 and NEVER calls _try_park_build_for_input.
    job76, attempt76 = _make_running_job_and_attempt(organization, workspace)
    gw76 = HostedHarnessGateway(require_provider=False)
    gw76.client = _FakeParkClient(_FakeParkSandbox(_authoring_tarball()))
    calls76: list[str] = []
    monkeypatch.setattr(
        gw76,
        "inspect",
        lambda _a: {"exit_code": 76, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gw76, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        gw76,
        "_reconcile_exit_76",
        lambda _a, _obs: (calls76.append("exit_76"), job76)[1],
    )
    monkeypatch.setattr(
        gw76,
        "_try_park_build_for_input",
        lambda _a, _code: (calls76.append("exit_79_checkpoint"), job76)[1],
    )
    assert gw76.reconcile_completed(attempt76) is job76
    assert calls76 == ["exit_76"]

    # 2. Exit 79 hits #8481 _try_park_build_for_input and NEVER calls _reconcile_exit_76.
    job79, attempt79 = _make_running_job_and_attempt(organization, workspace)
    gw79 = HostedHarnessGateway(require_provider=False)
    gw79.client = _FakeParkClient(_FakeParkSandbox(_authoring_tarball()))
    calls79: list[str] = []
    monkeypatch.setattr(
        gw79,
        "inspect",
        lambda _a: {"exit_code": 79, "logs": "", "process_logs": ""},
    )
    monkeypatch.setattr(gw79, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        gw79,
        "_reconcile_exit_76",
        lambda _a, _obs: (calls79.append("exit_76"), job79)[1],
    )
    monkeypatch.setattr(
        gw79,
        "_try_park_build_for_input",
        lambda _a, _code: (calls79.append(f"exit_79_checkpoint:{_code}"), job79)[1],
    )
    assert gw79.reconcile_completed(attempt79) is job79
    assert calls79 == ["exit_79_checkpoint:79"]


def _make_versioned_parked_env_job(
    organization,
    workspace,
    user,
    settings,
    *,
    question_id: str = "q_envvar0000000001",
    question_type: str = "supply_missing_env_var",
    subject: str = "APP_URL",
    secret: bool = False,
    options: list[str] | None = None,
    options_only: bool = False,
    versioned: bool = True,
):
    from simulate.models import (
        AgentDefinition,
        AgentVersion,
        HarnessAgentVersionRuntime,
    )
    from simulate.services.harness_agent_versions import create_agent_version

    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_VERSIONING_ENABLED = versioned

    parent_version = None
    if versioned:
        definition = AgentDefinition.no_workspace_objects.create(
            organization=organization,
            workspace=workspace,
            agent_name="Env Answer Agent",
            inbound=False,
        )
        parent_version = create_agent_version(
            definition,
            parent=None,
            env=None,
            source={"kind": "github", "repository": "acme/env-agent"},
            secret_values={"OPENAI_API_KEY": "sk-parent-key-000000000000"},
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
    admitted_q = {
        "schema_version": 2,
        "source": "build",
        "kind": "build_question",
        "question_id": question_id,
        "type": question_type,
        "subject": subject,
        "secret": secret,
        "multi": False,
        "options": list(options or []),
        "options_only": options_only,
        "evidence": [{"path": "app.py", "line": 12}],
        "title": f"{subject} is needed",
        "body": f"Provide {subject}.",
        "primary_label": "Continue",
        "warm_until": None,
        "parked": True,
        "expires_at": (now + timedelta(days=7)).isoformat(),
    }
    job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        agent_version=parent_version,
        run_id=uuid4(),
        idempotency_key=uuid4().hex,
        request_digest=uuid4().hex,
        schema_version="1.6",
        state=HostedHarnessJob.State.PARKED,
        current_stage=HostedHarnessJob.State.PARKED,
        current_attempt_number=1,
        seed=1,
        artifact_level="standard",
        max_artifact_bytes=1024,
        deadline_at=now + timedelta(hours=1),
        scenario_count=1,
        payload={
            "source": {"kind": "github", "repository": "acme/env-agent"},
            "agent": {"connector": "chat", "secret_refs": {}},
            "runtime": {"max_duration_seconds": 600, "parallelism": 1},
            "retry": {
                "max_infrastructure_attempts": 3,
                "initial_backoff_seconds": 5,
                "max_backoff_seconds": 60,
            },
            "metadata": {
                "input_requests": {"version": 1, "warm_seconds": 600},
                "authoring_object_key": "harness-authoring/test/parked-env.tar.gz",
                "build_questions": {question_id: admitted_q},
                "build_parked": {
                    "question_id": question_id,
                    "parked_at": now.isoformat(),
                    "expires_at": (now + timedelta(days=7)).isoformat(),
                    "attempt_number": 1,
                },
            },
        },
    )
    HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=1,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=now + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.COMPLETED,
        provider_ref="sbx-park-env-1",
        cleanup_verified_at=now,
    )
    conv = HostedHarnessConversation.no_workspace_objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        state=HostedHarnessConversation.State.WAITING_FOR_USER,
        blocking_input=admitted_q,
    )
    return job, conv, parent_version


def _park_second_question(job, conv, *, question_id, subject, secret=False):
    now = timezone.now()
    admitted_q = {
        "schema_version": 2,
        "source": "build",
        "kind": "build_question",
        "question_id": question_id,
        "type": "supply_missing_env_var",
        "subject": subject,
        "secret": secret,
        "multi": False,
        "options": [],
        "options_only": False,
        "evidence": [{"path": "app.py", "line": 20}],
        "title": f"{subject} is needed",
        "body": f"Provide {subject}.",
        "primary_label": "Continue",
        "warm_until": None,
        "parked": True,
        "expires_at": (now + timedelta(days=7)).isoformat(),
    }
    meta = dict(job.payload.get("metadata") or {})
    questions = dict(meta.get("build_questions") or {})
    questions[question_id] = admitted_q
    meta["build_questions"] = questions
    meta["build_parked"] = {
        "question_id": question_id,
        "parked_at": now.isoformat(),
        "expires_at": (now + timedelta(days=7)).isoformat(),
        "attempt_number": job.current_attempt_number,
    }
    job.payload = {**job.payload, "metadata": meta}
    job.state = HostedHarnessJob.State.PARKED
    job.current_stage = HostedHarnessJob.State.PARKED
    job.save(update_fields=["payload", "state", "current_stage", "updated_at"])
    conv.blocking_input = admitted_q
    conv.state = HostedHarnessConversation.State.WAITING_FOR_USER
    conv.save(update_fields=["blocking_input", "state", "updated_at"])


def test_parked_non_secret_env_var_answer_mints_child_version_and_keeps_build_input(
    organization, workspace, user, settings
):
    from simulate.models import AgentVersion
    from simulate.services.harness_agent_versions import stored_version_values
    from simulate.services.harness_build_questions import verified_pending_agent_version

    job, conv, parent_version = _make_versioned_parked_env_job(
        organization, workspace, user, settings
    )

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv,
            question_id="q_envvar0000000001",
            value="https://app.example.com",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    pending_id = job.payload["metadata"]["pending_agent_version_id"]
    assert pending_id and pending_id != str(parent_version.id)
    child = AgentVersion.no_workspace_objects.get(id=pending_id)
    assert stored_version_values(child.id)["APP_URL"] == "https://app.example.com"
    assert (
        stored_version_values(child.id)["OPENAI_API_KEY"]
        == "sk-parent-key-000000000000"
    )
    assert "APP_URL" in job.payload["agent"]["secret_refs"]
    assert job.payload["metadata"]["build_inputs"]["q_envvar0000000001"] == {
        "type": "supply_missing_env_var",
        "subject": "APP_URL",
        "value": "https://app.example.com",
        "secret_ref_alias": None,
        "agent_version_id": pending_id,
    }
    assert verified_pending_agent_version(job).id == child.id
    dispatched = prepare_dispatch_payload(job.payload, {}, job=job)
    assert (
        "agent_version_id"
        not in dispatched["metadata"]["build_inputs"]["q_envvar0000000001"]
    )
    assert dispatched["metadata"]["build_inputs"]["q_envvar0000000001"]["value"] == (
        "https://app.example.com"
    )


def test_chained_non_secret_env_var_answers_preserve_both_values_on_child_version(
    organization, workspace, user, settings
):
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import stored_version_values

    job, conv, _parent = _make_versioned_parked_env_job(
        organization, workspace, user, settings
    )

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv,
            question_id="q_envvar0000000001",
            value="https://app.example.com",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    child1_id = job.payload["metadata"]["pending_agent_version_id"]

    _park_second_question(
        job,
        conv,
        question_id="q_envvar0000000002",
        subject="AGENT_VERSION",
        secret=False,
    )
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv,
            question_id="q_envvar0000000002",
            value="3",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    child2_id = job.payload["metadata"]["pending_agent_version_id"]
    assert child2_id != child1_id
    rt2 = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=child2_id
    )
    assert str(rt2.parent.agent_version_id) == child1_id
    values = stored_version_values(child2_id)
    assert values["APP_URL"] == "https://app.example.com"
    assert values["AGENT_VERSION"] == "3"
    assert values["OPENAI_API_KEY"] == "sk-parent-key-000000000000"


def test_chained_secret_answers_preserve_both_values_on_child_version(
    organization, workspace, user, settings
):
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import stored_version_values
    from simulate.services.harness_build_questions import answer_build_secret

    job, conv, _parent = _make_versioned_parked_env_job(
        organization,
        workspace,
        user,
        settings,
        question_id="q_a1b2c3d4e5f60001",
        subject="AMAP_API_KEY",
        secret=True,
    )

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_secret(
            job,
            question_id="q_a1b2c3d4e5f60001",
            value="amap-secret-first-111111111",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    child1_id = job.payload["metadata"]["pending_agent_version_id"]

    _park_second_question(
        job,
        conv,
        question_id="q_a1b2c3d4e5f60002",
        subject="TAVILY_API_KEY",
        secret=True,
    )
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_secret(
            job,
            question_id="q_a1b2c3d4e5f60002",
            value="tavily-secret-second-222222",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    child2_id = job.payload["metadata"]["pending_agent_version_id"]
    assert child2_id != child1_id
    rt2 = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=child2_id
    )
    assert str(rt2.parent.agent_version_id) == child1_id
    values = stored_version_values(child2_id)
    assert values["AMAP_API_KEY"] == "amap-secret-first-111111111"
    assert values["TAVILY_API_KEY"] == "tavily-secret-second-222222"
    assert values["OPENAI_API_KEY"] == "sk-parent-key-000000000000"


def test_non_secret_env_var_answer_reaches_run_with_certify_off(
    organization, workspace, user, settings
):
    """End-to-end certify-off regression: answering APP_URL, completing the build,
    activating the pending version, and preparing a run job resolves APP_URL via
    apply_agent_version + PlatformSecretResolver without hitting version_not_runnable."""
    from simulate.models import (
        HarnessAgentVersionRuntime,
        HarnessEnvironmentVersion,
        HarnessSuiteVersion,
    )
    from simulate.services.harness_agent_versions import apply_agent_version
    from simulate.services.harness_build_questions import activate_pending_agent_version
    from simulate.services.hosted_harness import RUN_DROPPED_METADATA, resolve_run_pins
    from simulate.services.hosted_harness_gateway import PlatformSecretResolver

    settings.HARNESS_BUNDLE_CERTIFY_ENABLED = False
    job, conv, _parent = _make_versioned_parked_env_job(
        organization, workspace, user, settings
    )

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv,
            question_id="q_envvar0000000001",
            value="https://app.example.com",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    pending_id = job.payload["metadata"]["pending_agent_version_id"]

    # Simulate build completing with sealed default environment + suite versions.
    env_v = HarnessEnvironmentVersion.objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        version_number=1,
        archive_size=0,
        documents={},
    )
    suite_v = HarnessSuiteVersion.objects.create(
        job=job,
        organization=organization,
        workspace=workspace,
        version_number=1,
        archive_size=0,
        documents={},
    )
    job.state = HostedHarnessJob.State.COMPLETED
    job.current_stage = "completed"
    job.environment_version = env_v
    job.suite_version = suite_v
    job.save(
        update_fields=[
            "state",
            "current_stage",
            "environment_version",
            "suite_version",
            "updated_at",
        ]
    )

    with patch(
        "simulate.services.harness_agent_versions._run_preflight",
        return_value=(True, {"ready": True, "checks": []}),
    ):
        assert activate_pending_agent_version(job) is True

    job.refresh_from_db()
    assert str(job.agent_version_id) == pending_id
    assert "pending_agent_version_id" not in job.payload["metadata"]

    # With certify off, resolving run pins against the completed env MUST succeed
    # (no version_not_runnable) and pin to the activated child version.
    pins = resolve_run_pins(job)
    assert pins is not None
    assert pins.agent_version is not None
    assert str(pins.agent_version.id) == pending_id

    runtime = HarnessAgentVersionRuntime.no_workspace_objects.get(
        agent_version_id=pins.agent_version.id
    )
    run_payload = json.loads(json.dumps(job.payload))
    for dropped in RUN_DROPPED_METADATA:
        run_payload.get("metadata", {}).pop(dropped, None)
    apply_agent_version(run_payload, runtime, environment_id=job.id)
    assert "APP_URL" in run_payload["agent"]["secret_refs"]

    now = timezone.now()
    run_job = HostedHarnessJob.no_workspace_objects.create(
        organization=organization,
        workspace=workspace,
        environment=job,
        agent_version=pins.agent_version,
        environment_version=pins.environment_version,
        suite_version=pins.suite_version,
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
    resolved = PlatformSecretResolver().resolve(run_job)
    assert resolved["APP_URL"] == "https://app.example.com"
    assert resolved["OPENAI_API_KEY"] == "sk-parent-key-000000000000"


def test_choose_build_override_answer_creates_no_agent_version(
    organization, workspace, user, settings
):
    from simulate.models import AgentVersion

    job, conv, _parent = _make_versioned_parked_env_job(
        organization,
        workspace,
        user,
        settings,
        question_id="q_override00000001",
        question_type="choose_build_override",
        subject="python_version",
        options=["3.11", "3.12"],
        options_only=True,
    )
    before_versions = AgentVersion.no_workspace_objects.count()

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv,
            question_id="q_override00000001",
            value="3.12",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    assert AgentVersion.no_workspace_objects.count() == before_versions
    assert "pending_agent_version_id" not in job.payload["metadata"]
    assert (
        "agent_version_id"
        not in job.payload["metadata"]["build_inputs"]["q_override00000001"]
    )
    assert job.payload["metadata"]["build_overrides"]["python_version"] == "3.12"


@pytest.mark.parametrize("case", ["versioning_off", "unpinned"])
def test_non_secret_env_var_answer_versioning_off_or_unpinned_mints_ref_without_child(
    organization, workspace, user, settings, case
):
    from simulate.models import AgentVersion, HostedHarnessSecret

    job, conv, _parent = _make_versioned_parked_env_job(
        organization,
        workspace,
        user,
        settings,
        versioned=(case == "versioning_off"),
    )
    if case == "versioning_off":
        settings.HARNESS_VERSIONING_ENABLED = False
    else:
        settings.HARNESS_VERSIONING_ENABLED = True

    before_versions = AgentVersion.no_workspace_objects.count()
    before_secrets = HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization
    ).count()

    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv,
            question_id="q_envvar0000000001",
            value="https://app.example.com",
            user=user,
            base_url="https://api.futureagi.test",
        )

    job.refresh_from_db()
    assert AgentVersion.no_workspace_objects.count() == before_versions
    assert (
        HostedHarnessSecret.no_workspace_objects.filter(
            organization=organization
        ).count()
        == before_secrets + 1
    )
    assert "APP_URL" in job.payload["agent"]["secret_refs"]
    assert "pending_agent_version_id" not in job.payload["metadata"]
    assert (
        "agent_version_id"
        not in job.payload["metadata"]["build_inputs"]["q_envvar0000000001"]
    )


def test_parked_non_secret_env_var_rollback_deletes_minted_secret_and_restores_payload(
    organization, workspace, user, settings
):
    from simulate.models import HostedHarnessSecret

    job, conv, _parent = _make_versioned_parked_env_job(
        organization, workspace, user, settings
    )
    before_secrets = HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization
    ).count()

    with patch(
        "simulate.services.harness_build_retry.resume_parked_build",
        side_effect=RuntimeError("temporal unavailable"),
    ):
        with pytest.raises(RuntimeError, match="temporal unavailable"):
            answer_build_question(
                conv,
                question_id="q_envvar0000000001",
                value="https://app.example.com",
                user=user,
                base_url="https://api.futureagi.test",
            )

    job.refresh_from_db()
    assert (
        HostedHarnessSecret.no_workspace_objects.filter(
            organization=organization
        ).count()
        == before_secrets
    )
    assert "q_envvar0000000001" not in (
        job.payload["metadata"].get("build_inputs") or {}
    )
    assert "pending_agent_version_id" not in job.payload["metadata"]
    assert "APP_URL" not in (job.payload["agent"].get("secret_refs") or {})


def test_exit_76_auto_resume_failure_restores_previous_pending_agent_version_in_chain(
    organization, workspace, user, settings, monkeypatch
):
    """When exit-76 auto-resume fails on a chained 2nd env_var answer, popping the
    2nd build_input restores pending_agent_version_id to the 1st answer's child version;
    popping the only versioned entry clears pending_agent_version_id."""
    job, conv, _parent = _make_versioned_parked_env_job(
        organization, workspace, user, settings
    )
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv,
            question_id="q_envvar0000000001",
            value="https://app.example.com",
            user=user,
            base_url="https://api.futureagi.test",
        )
    job.refresh_from_db()
    child1_id = job.payload["metadata"]["pending_agent_version_id"]

    # Simulate attempt 2 running, opening q2 (non-secret env_var), user answering q2
    # while warm right as exit-76 arrives, then auto-resume raising.
    now = timezone.now()
    q2 = "q_envvar0000000002"
    admitted_q2 = {
        "schema_version": 2,
        "source": "build",
        "kind": "build_question",
        "question_id": q2,
        "type": "supply_missing_env_var",
        "subject": "AGENT_VERSION",
        "secret": False,
        "multi": False,
        "options": [],
        "options_only": False,
        "evidence": [{"path": "app.py", "line": 20}],
        "title": "AGENT_VERSION is needed",
        "body": "Provide AGENT_VERSION.",
        "primary_label": "Continue",
        "warm_until": None,
        "parked": False,
        "expires_at": None,
    }
    meta = dict(job.payload.get("metadata") or {})
    qs = dict(meta.get("build_questions") or {})
    qs[q2] = admitted_q2
    meta["build_questions"] = qs
    job.payload = {**job.payload, "metadata": meta}
    job.state = HostedHarnessJob.State.RUNNING
    job.current_stage = "validating_environment"
    job.current_attempt_number = 2
    job.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "current_attempt_number",
            "updated_at",
        ]
    )
    attempt2 = HostedHarnessAttempt.objects.create(
        job=job,
        attempt_number=2,
        token_hash="2" * 64,
        fence_hash="2" * 64,
        expires_at=now + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-park-2",
    )
    conv.blocking_input = admitted_q2
    conv.state = HostedHarnessConversation.State.WAITING_FOR_USER
    conv.save(update_fields=["blocking_input", "state", "updated_at"])

    # Answer q2 while warm -> chains child2 onto child1.
    answer_build_question(
        conv,
        question_id=q2,
        value="3",
        user=user,
        sandbox=None,
    )
    job.refresh_from_db()
    child2_id = job.payload["metadata"]["pending_agent_version_id"]
    assert child2_id != child1_id

    sandbox = _FakeParkSandbox(_authoring_tarball())
    client = _FakeParkClient(sandbox)
    gw = HostedHarnessGateway(require_provider=False)
    gw.client = client

    def _fake_store(target_job, body, *, advance_lifecycle=True):
        m = dict(target_job.payload.get("metadata") or {})
        m["authoring_object_key"] = "harness-authoring/test/chain-pop.tar.gz"
        target_job.payload = {**target_job.payload, "metadata": m}
        target_job.save(update_fields=["payload", "updated_at"])
        return m["authoring_object_key"]

    monkeypatch.setattr(
        gw, "inspect", lambda _a: {"exit_code": 76, "logs": "", "process_logs": ""}
    )
    monkeypatch.setattr(gw, "_capture_diagnostics", lambda *a, **kw: None)
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway.store_authoring_archive", _fake_store
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_spend",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.services.hosted_harness_gateway._read_harness_usage",
        lambda *a, **kw: None,
    )
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_usage.schedule_usage_seal", lambda _id: True
    )
    monkeypatch.setattr(
        "simulate.services.harness_build_retry.resume_parked_build",
        lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("resume failed")),
    )

    result_job = gw.reconcile_completed(attempt2)
    result_job.refresh_from_db()
    assert result_job.state == HostedHarnessJob.State.PARKED
    assert q2 not in result_job.payload["metadata"]["build_inputs"]
    assert "q_envvar0000000001" in result_job.payload["metadata"]["build_inputs"]
    assert result_job.payload["metadata"]["pending_agent_version_id"] == child1_id


def test_exit_76_auto_resume_failure_clears_only_version_and_orders_multi_remaining(
    organization, workspace, user, settings, monkeypatch
):
    """Covers the two remaining gateway pop branches:
    1) Popping the only versioned non-secret env_var entry clears pending_agent_version_id.
    2) Popping a 3rd entry when 2 remain selects the highest version_number even when
       the earlier question_id sorts lexicographically after the newer one."""
    # --- Case 1: popping the single versioned non-secret entry clears pending_agent_version_id ---
    job1, conv1, _parent1 = _make_versioned_parked_env_job(
        organization, workspace, user, settings, question_id="q_1111111111111111"
    )
    job1.state = HostedHarnessJob.State.RUNNING
    job1.current_stage = "validating_environment"
    job1.save(update_fields=["state", "current_stage", "updated_at"])
    attempt1 = job1.attempts.get(attempt_number=1)
    attempt1.state = HostedHarnessAttempt.State.RUNNING
    attempt1.cleanup_verified_at = None
    attempt1.save(update_fields=["state", "cleanup_verified_at", "updated_at"])

    answer_build_question(
        conv1,
        question_id="q_1111111111111111",
        value="https://only.example.com",
        user=user,
        sandbox=None,
    )
    job1.refresh_from_db()
    assert job1.payload["metadata"].get("pending_agent_version_id")

    def _run_failed_exit76(target_job, target_attempt):
        gw = HostedHarnessGateway(require_provider=False)
        gw.client = _FakeParkClient(_FakeParkSandbox(_authoring_tarball()))

        def _fake_store(j, _body, *, advance_lifecycle=True):
            m = dict(j.payload.get("metadata") or {})
            m["authoring_object_key"] = "harness-authoring/test/pop.tar.gz"
            j.payload = {**j.payload, "metadata": m}
            j.save(update_fields=["payload", "updated_at"])
            return m["authoring_object_key"]

        monkeypatch.setattr(
            gw, "inspect", lambda _a: {"exit_code": 76, "logs": "", "process_logs": ""}
        )
        monkeypatch.setattr(gw, "_capture_diagnostics", lambda *a, **kw: None)
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway.store_authoring_archive",
            _fake_store,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_spend",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            "simulate.services.hosted_harness_gateway._read_harness_usage",
            lambda *a, **kw: None,
        )
        monkeypatch.setattr(
            "simulate.tasks.hosted_harness_usage.schedule_usage_seal",
            lambda _id: True,
        )
        with patch(
            "simulate.services.harness_build_retry.resume_parked_build",
            side_effect=RuntimeError("resume failed"),
        ):
            return gw.reconcile_completed(target_attempt)

    res1 = _run_failed_exit76(job1, attempt1)
    res1.refresh_from_db()
    assert res1.state == HostedHarnessJob.State.PARKED
    assert "q_1111111111111111" not in res1.payload["metadata"]["build_inputs"]
    assert "pending_agent_version_id" not in res1.payload["metadata"]

    # --- Case 2: 3-entry chain where q1 ("q_ffff...") > q2 ("q_0000...") lexicographically ---
    job3, conv3, _parent3 = _make_versioned_parked_env_job(
        organization,
        workspace,
        user,
        settings,
        question_id="q_ffffffff00000001",
        subject="FIRST_VAR",
    )
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv3,
            question_id="q_ffffffff00000001",
            value="first",
            user=user,
            base_url="https://api.futureagi.test",
        )
    job3.refresh_from_db()
    child1_id = job3.payload["metadata"]["pending_agent_version_id"]

    _park_second_question(
        job3,
        conv3,
        question_id="q_0000000000000002",
        subject="SECOND_VAR",
        secret=False,
    )
    with patch("simulate.temporal.client.start_hosted_harness_gateway_workflow"):
        answer_build_question(
            conv3,
            question_id="q_0000000000000002",
            value="second",
            user=user,
            base_url="https://api.futureagi.test",
        )
    job3.refresh_from_db()
    child2_id = job3.payload["metadata"]["pending_agent_version_id"]
    assert child2_id != child1_id

    # Open 3rd question on a running attempt, answer warm, then fail exit-76 auto-resume.
    now = timezone.now()
    q3 = "q_5555555500000003"
    admitted_q3 = {
        "schema_version": 2,
        "source": "build",
        "kind": "build_question",
        "question_id": q3,
        "type": "supply_missing_env_var",
        "subject": "THIRD_VAR",
        "secret": False,
        "multi": False,
        "options": [],
        "options_only": False,
        "evidence": [{"path": "app.py", "line": 30}],
        "title": "THIRD_VAR is needed",
        "body": "Provide THIRD_VAR.",
        "primary_label": "Continue",
        "warm_until": None,
        "parked": False,
        "expires_at": None,
    }
    meta3 = dict(job3.payload.get("metadata") or {})
    qs3 = dict(meta3.get("build_questions") or {})
    qs3[q3] = admitted_q3
    meta3["build_questions"] = qs3
    job3.payload = {**job3.payload, "metadata": meta3}
    job3.state = HostedHarnessJob.State.RUNNING
    job3.current_stage = "validating_environment"
    job3.current_attempt_number = 3
    job3.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "current_attempt_number",
            "updated_at",
        ]
    )
    attempt3 = HostedHarnessAttempt.objects.create(
        job=job3,
        attempt_number=3,
        token_hash="3" * 64,
        fence_hash="3" * 64,
        expires_at=now + timedelta(minutes=10),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-park-3",
    )
    conv3.blocking_input = admitted_q3
    conv3.state = HostedHarnessConversation.State.WAITING_FOR_USER
    conv3.save(update_fields=["blocking_input", "state", "updated_at"])

    answer_build_question(conv3, question_id=q3, value="third", user=user, sandbox=None)
    job3.refresh_from_db()
    assert job3.payload["metadata"]["pending_agent_version_id"] not in (
        child1_id,
        child2_id,
    )

    res3 = _run_failed_exit76(job3, attempt3)
    res3.refresh_from_db()
    assert res3.state == HostedHarnessJob.State.PARKED
    assert q3 not in res3.payload["metadata"]["build_inputs"]
    # Must select child2_id (higher version_number) despite q1 sorting after q2 in JSONB!
    assert res3.payload["metadata"]["pending_agent_version_id"] == child2_id


def test_non_secret_env_var_store_failure_uses_non_secret_copy_and_preserves_policy_errors(
    organization, workspace, user, settings
):
    from simulate.models import HostedHarnessSecret

    job, conv, _parent = _make_versioned_parked_env_job(
        organization, workspace, user, settings
    )
    before_secrets = HostedHarnessSecret.no_workspace_objects.filter(
        organization=organization
    ).count()

    # Transient backend failure -> non-secret error code & copy, minted secret cleaned up.
    with patch(
        "simulate.services.harness_agent_versions.change_credentials",
        side_effect=RuntimeError("db write failed"),
    ):
        with pytest.raises(HostedHarnessError) as exc_info:
            answer_build_question(
                conv,
                question_id="q_envvar0000000001",
                value="https://app.example.com",
                user=user,
                base_url="https://api.futureagi.test",
            )
    assert exc_info.value.code == "build_env_store_failed"
    assert "secret" not in exc_info.value.message.lower()
    assert (
        HostedHarnessSecret.no_workspace_objects.filter(
            organization=organization
        ).count()
        == before_secrets
    )

    # Deterministic policy HostedHarnessError -> preserved directly, minted secret cleaned up.
    with patch(
        "simulate.services.harness_agent_versions.change_credentials",
        side_effect=HostedHarnessError(
            "value_made_by_environment",
            "APP_URL is managed by the environment.",
            status_code=422,
        ),
    ):
        with pytest.raises(HostedHarnessError) as policy_exc:
            answer_build_question(
                conv,
                question_id="q_envvar0000000001",
                value="https://app.example.com",
                user=user,
                base_url="https://api.futureagi.test",
            )
    assert policy_exc.value.code == "value_made_by_environment"
    assert policy_exc.value.status_code == 422
    assert (
        HostedHarnessSecret.no_workspace_objects.filter(
            organization=organization
        ).count()
        == before_secrets
    )

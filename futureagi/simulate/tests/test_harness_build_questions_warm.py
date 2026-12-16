"""Warm-window tests for PLAT-3 §6.3 ``inspect()``, TTL renewal, and answer delivery."""

from __future__ import annotations

import io
import json
import tarfile
from datetime import timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import (
    HostedHarnessAttempt,
    HostedHarnessConversation,
    HostedHarnessJob,
)
from simulate.services.harness_build_questions import (
    ANSWER_PATH,
    REQUEST_PATH,
    answer_build_question,
)
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    HostedSourceAcquirer,
)

pytestmark = pytest.mark.django_db


def _make_archive() -> bytes:
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        body = b'import os\nregion = os.getenv("MAP_REGION")\n'
        info = tarfile.TarInfo(name="source/app.py")
        info.size = len(body)
        tar.addfile(info, io.BytesIO(body))
    return buf.getvalue()


class _FakeSandbox:
    def __init__(self):
        self.id = "sbx-warm-1"
        self.files: dict[str, bytes] = {
            "/run/futureagi/entrypoint-command-id": b"cmd-1",
        }
        self.uploads: list[tuple[str, bytes]] = []
        self.process = self
        self.fs = self
        self.exit_code: int | None = None

    def download_file(self, path: str, _timeout: int = 15) -> bytes:
        return self.files[path]

    def upload_file(self, data: bytes, path: str) -> None:
        self.files[path] = data
        self.uploads.append((path, data))

    def get_session_command(self, _session, _cmd_id, **_kwargs):
        return SimpleNamespace(exit_code=self.exit_code, status="running")

    def exec(self, command: str, timeout: int = 15):
        if REQUEST_PATH in command:
            if getattr(self, "transient_error", False):
                return SimpleNamespace(exit_code=1, result="")
            if REQUEST_PATH in self.files:
                return SimpleNamespace(exit_code=0, result=self.files[REQUEST_PATH])
            return SimpleNamespace(exit_code=44, result="")
        from simulate.tests.sandbox_reads import reading_exec

        return reading_exec(self.files)(command, timeout=timeout)


class _FakeClient:
    name = "e2b"

    def __init__(self, sandbox: _FakeSandbox):
        self.sandbox = sandbox
        self.renew_calls: list[int] = []

    def get(self, _ref: str, **_kwargs):
        return self.sandbox

    def renew_ttl(self, _sandbox, ttl_seconds: int) -> None:
        self.renew_calls.append(ttl_seconds)


def _make_job_and_attempt(organization, workspace):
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
        expires_at=now + timedelta(seconds=120),
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref="sbx-warm-1",
    )
    return job, attempt


def test_warm_question_open_renew_deliver_and_clear(
    organization, workspace, user, settings, monkeypatch
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_BUILD_QUESTION_WARM_SECONDS = 600

    job, attempt = _make_job_and_attempt(organization, workspace)
    sandbox = _FakeSandbox()
    client = _FakeClient(sandbox)
    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    archive = _make_archive()
    monkeypatch.setattr(
        HostedSourceAcquirer, "acquire", lambda _self, _job: (archive, "a" * 40)
    )
    monkeypatch.setattr(gateway, "_sync_offline_control", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)

    qid = "q_0123456789abcdef"
    sandbox.files[REQUEST_PATH] = json.dumps(
        {
            "schema_version": 1,
            "question_id": qid,
            "type": "supply_missing_env_var",
            "subject": "MAP_REGION",
            "secret": False,
            "options": [],
            "evidence": [{"path": "app.py", "line": 2}],
            "reason_code": "runtime_env_var_missing",
            "asked_at": 1765450000.0,
        }
    ).encode("utf-8")

    initial_expires = attempt.expires_at
    # Poll 1: inspect admits & opens warm question, renews TTL, extends attempt.expires_at.
    gateway.inspect(attempt)

    attempt.refresh_from_db()
    conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
    assert conv.state == HostedHarnessConversation.State.WAITING_FOR_USER
    assert conv.blocking_input is not None
    assert conv.blocking_input["source"] == "build"
    assert conv.blocking_input["question_id"] == qid
    assert conv.blocking_input["warm_until"] is not None
    assert conv.blocking_input["parked"] is False
    assert client.renew_calls == [780]
    assert attempt.expires_at > initial_expires

    # Poll 2 while still waiting: renews TTL again.
    gateway.inspect(attempt)
    assert client.renew_calls == [780, 780]
    assert [p for p, _ in sandbox.uploads if p == ANSWER_PATH] == []

    # User answers while warm: uploads answer once immediately.
    msg = answer_build_question(
        conv,
        question_id=qid,
        value="us-east-1",
        user=user,
        sandbox=sandbox,
    )
    assert msg.content == "Provided MAP_REGION"
    answer_uploads = [body for p, body in sandbox.uploads if p == ANSWER_PATH]
    assert len(answer_uploads) == 1
    assert json.loads(answer_uploads[0].decode()) == {
        "schema_version": 1,
        "question_id": qid,
        "action": "answer",
        "value": "us-east-1",
    }

    # Poll 3 while request file still exists: re-uploads idempotently.
    gateway.inspect(attempt)
    answer_uploads = [body for p, body in sandbox.uploads if p == ANSWER_PATH]
    assert len(answer_uploads) == 2

    # ALK consumes the answer and removes input-request.json.
    del sandbox.files[REQUEST_PATH]

    # Poll 4: no more answer uploads; blocking_input clears.
    gateway.inspect(attempt)
    answer_uploads = [body for p, body in sandbox.uploads if p == ANSWER_PATH]
    assert len(answer_uploads) == 2
    conv.refresh_from_db()
    assert conv.blocking_input is None
    assert conv.state != HostedHarnessConversation.State.WAITING_FOR_USER


def test_warm_question_never_shortens_long_sandbox_lease(
    organization, workspace, settings, monkeypatch
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    settings.HARNESS_BUILD_QUESTION_WARM_SECONDS = 600

    job, attempt = _make_job_and_attempt(organization, workspace)
    # Long 7200s build lease: opening a 600s warm question must NOT cut it down to 780s.
    attempt.expires_at = timezone.now() + timedelta(seconds=7200)
    attempt.save(update_fields=["expires_at"])

    sandbox = _FakeSandbox()
    client = _FakeClient(sandbox)
    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    archive = _make_archive()
    monkeypatch.setattr(
        HostedSourceAcquirer, "acquire", lambda _self, _job: (archive, "a" * 40)
    )
    monkeypatch.setattr(gateway, "_sync_offline_control", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)

    sandbox.files[REQUEST_PATH] = json.dumps(
        {
            "schema_version": 1,
            "question_id": "q_1111222233334444",
            "type": "supply_missing_env_var",
            "subject": "MAP_REGION",
            "secret": False,
            "options": [],
            "evidence": [{"path": "app.py", "line": 2}],
            "reason_code": "runtime_env_var_missing",
            "asked_at": 1765450000.0,
        }
    ).encode("utf-8")

    gateway.inspect(attempt)
    assert len(client.renew_calls) == 1
    assert client.renew_calls[0] >= 7000


def test_transient_read_error_never_clears_open_question_and_rejected_deduped(
    organization, workspace, user, settings, monkeypatch
):
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job, attempt = _make_job_and_attempt(organization, workspace)
    sandbox = _FakeSandbox()
    client = _FakeClient(sandbox)

    acquire_calls = []
    archive = _make_archive()

    def _counting_acquire(_self, j):
        acquire_calls.append(j.id)
        return archive, "a" * 40

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    monkeypatch.setattr(HostedSourceAcquirer, "acquire", _counting_acquire)
    monkeypatch.setattr(gateway, "_sync_offline_control", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_sync_authoring_progress", lambda *a, **kw: None)
    monkeypatch.setattr(gateway, "_capture_diagnostics", lambda *a, **kw: None)

    # Forged request (env var not in source): rejected once, deduped on subsequent polls.
    sandbox.files[REQUEST_PATH] = json.dumps(
        {
            "schema_version": 1,
            "question_id": "q_deadbeefdeadbeef",
            "type": "supply_missing_env_var",
            "subject": "FAKE_KEY",
            "secret": True,
            "options": [],
            "evidence": [{"path": "app.py", "line": 2}],
            "reason_code": "runtime_env_var_missing",
            "asked_at": 1765450000.0,
        }
    ).encode("utf-8")
    gateway.inspect(attempt)
    gateway.inspect(attempt)
    assert len(acquire_calls) == 1

    # Valid question opened, answered, then transient read error must NOT clear blocking_input.
    qid = "q_0123456789abcdef"
    sandbox.files[REQUEST_PATH] = json.dumps(
        {
            "schema_version": 1,
            "question_id": qid,
            "type": "supply_missing_env_var",
            "subject": "MAP_REGION",
            "secret": False,
            "options": [],
            "evidence": [{"path": "app.py", "line": 2}],
            "reason_code": "runtime_env_var_missing",
            "asked_at": 1765450000.0,
        }
    ).encode("utf-8")
    gateway.inspect(attempt)
    conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
    answer_build_question(
        conv, question_id=qid, value="eu-west-1", user=user, sandbox=sandbox
    )

    sandbox.transient_error = True
    gateway.inspect(attempt)
    conv.refresh_from_db()
    assert conv.blocking_input is not None


def test_sync_build_questions_uses_hosted_source_acquirer_on_real_gateway(
    organization, workspace, settings, monkeypatch
):
    """Regression: HostedHarnessGateway has no ``source_acquirer`` attribute;
    ``_sync_build_questions`` must call ``HostedSourceAcquirer().acquire(job)``."""
    settings.HARNESS_TYPED_QUESTIONS_ENABLED = True
    job, attempt = _make_job_and_attempt(organization, workspace)
    sandbox = _FakeSandbox()
    client = _FakeClient(sandbox)

    gateway = HostedHarnessGateway(require_provider=False)
    gateway.client = client
    assert not hasattr(gateway, "source_acquirer")

    acquired_for = []
    archive = _make_archive()

    def _acquire(_self, target_job):
        acquired_for.append(target_job.id)
        return archive, "a" * 40

    monkeypatch.setattr(HostedSourceAcquirer, "acquire", _acquire)

    qid = "q_9999888877776666"
    sandbox.files[REQUEST_PATH] = json.dumps(
        {
            "schema_version": 1,
            "question_id": qid,
            "type": "supply_missing_env_var",
            "subject": "MAP_REGION",
            "secret": False,
            "options": [],
            "evidence": [{"path": "app.py", "line": 2}],
            "reason_code": "runtime_env_var_missing",
            "asked_at": 1765450000.0,
        }
    ).encode("utf-8")

    gateway._sync_build_questions(attempt, sandbox)

    assert acquired_for == [job.id]
    conv = HostedHarnessConversation.no_workspace_objects.get(job=job)
    assert conv.blocking_input is not None
    assert conv.blocking_input["question_id"] == qid

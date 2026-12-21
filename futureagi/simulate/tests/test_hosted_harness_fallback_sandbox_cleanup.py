"""Fallback teardown during hosted sandbox creation retries and durably reaps
any sandbox whose initial deletion fails or goes unacknowledged."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.services.chat_sandbox_cleanup import (
    retain_pending_sandbox_stop,
    retry_pending_sandbox_stops,
)
from simulate.services.hosted_harness import LaunchStopped, create_hosted_job
from simulate.services.hosted_harness_gateway import (
    HostedHarnessGateway,
    HostedSourceAcquirer,
)
from simulate.services.hosted_sandbox import SandboxNotFoundError
from simulate.tasks.harness_nudges import stop_harness_nudge_sandbox
from simulate.tests.hosted_job_payloads import hosted_job_payload as _payload

pytestmark = pytest.mark.django_db


class _PendingCleanupStorage:
    """In-memory object store supporting detached sandbox cleanup markers."""

    def __init__(self) -> None:
        self.objects: dict[str, bytes] = {}

    def bucket_exists(self, _bucket: str) -> bool:
        return True

    def put_object(
        self, bucket_name: str, object_name: str, data, length: int, **_kwargs
    ) -> None:
        del bucket_name, length
        self.objects[object_name] = data.read()

    def list_objects(self, _bucket: str, prefix: str = "", recursive: bool = False):
        del recursive
        return [
            SimpleNamespace(object_name=key)
            for key in list(self.objects)
            if key.startswith(prefix)
        ]

    def remove_object(self, _bucket: str, key: str) -> None:
        self.objects.pop(key, None)


class _SandboxClient:
    """Provider double whose delete outcomes are scripted per call."""

    name = "daytona"
    runtime_name = "alk-hosted-v1"
    runtime_digest = ""
    max_egress_domains = 20
    create_timeout_seconds = 300
    supports_adjustments = True

    def __init__(
        self,
        sandbox_id: str,
        *,
        on_create,
        delete_outcomes: list[object],
        confirm_deleted_on_falsy: bool = False,
    ) -> None:
        self.sandbox = SimpleNamespace(id=sandbox_id)
        self._on_create = on_create
        self._delete_outcomes = list(delete_outcomes)
        self._confirm_deleted_on_falsy = confirm_deleted_on_falsy
        self.delete_calls = 0
        self.deleted = False

    def create(self, _params, **_kwargs):
        self._on_create()
        return self.sandbox

    def get(self, sandbox_id: str, request_timeout: int | None = None):
        del request_timeout
        if self.deleted or sandbox_id != self.sandbox.id:
            raise SandboxNotFoundError("sandbox not found", status_code=404)
        return self.sandbox

    def delete(self, _sandbox, **_kwargs):
        self.delete_calls += 1
        outcome = self._delete_outcomes.pop(0) if self._delete_outcomes else True
        if isinstance(outcome, BaseException):
            raise outcome
        if outcome or self._confirm_deleted_on_falsy:
            self.deleted = True
        return outcome


@pytest.fixture(autouse=True)
def _isolate_hosted_environment(settings, monkeypatch):
    settings.ALK_HOSTED_BUILDER_SESSION = False
    settings.ALK_HOSTED_SIMULATOR_SECRET_ENV = {}
    for name in (
        "AGENTCC_BASE_URL",
        "ALK_HOSTED_AGENTCC_BASE_URL",
        "AGENTCC_INTERNAL_API_KEY",
        "AGENTCC_HARNESS_API_KEY",
        "ALK_HOSTED_AGENTCC_MODEL",
        "ALK_HARNESS",
        "ALK_HARNESS_MODEL",
        "SIMULATOR_STT_PROVIDER",
        "SIMULATOR_TTS_PROVIDER",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AGENTCC_BASE_URL", "https://gateway.example.test")
    monkeypatch.setenv("AGENTCC_HARNESS_API_KEY", "harness-virtual-key")
    monkeypatch.setattr(
        "simulate.tasks.hosted_harness_conversation.schedule_conversation_runtime",
        lambda _conversation_id, _base_url: None,
    )


@pytest.fixture
def pending_storage(monkeypatch):
    from tfc.utils import storage_client

    fake = _PendingCleanupStorage()
    monkeypatch.setattr(storage_client, "_client", fake)
    return fake


def _fallback_settle(job: HostedHarnessJob) -> None:
    """Simulate a direct fallback teardown before sandbox creation finishes."""
    HostedHarnessGateway(require_provider=False).cancel(job, reason="user_canceled")


def _gateway_for(client: _SandboxClient) -> HostedHarnessGateway:
    gateway = object.__new__(HostedHarnessGateway)
    gateway.client = client
    return gateway


def test_fallback_teardown_retries_transient_sandbox_delete_immediately(
    organization, monkeypatch, pending_storage
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="fallback-retry-delete"
    )
    client = _SandboxClient(
        "sbx-transient",
        on_create=lambda: _fallback_settle(job),
        delete_outcomes=[RuntimeError("provider 503"), True],
    )
    gateway = _gateway_for(client)
    monkeypatch.setattr(HostedSourceAcquirer, "acquire", lambda *args: (b"source", ""))

    with patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as scheduled:
        with pytest.raises(LaunchStopped):
            gateway.launch(job, endpoint_base_url="https://platform.example.com")

    job.refresh_from_db()
    assert job.state == HostedHarnessJob.State.CANCELED
    assert client.delete_calls == 2
    assert client.deleted is True
    scheduled.assert_not_called()
    assert pending_storage.objects == {}


def test_fallback_teardown_persists_and_reaps_sandbox_after_persistent_delete_failure(
    organization, monkeypatch, pending_storage
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="fallback-reap-delete"
    )
    client = _SandboxClient(
        "sbx-reaped",
        on_create=lambda: _fallback_settle(job),
        delete_outcomes=[
            RuntimeError("provider outage 1"),
            RuntimeError("provider outage 2"),
            True,
        ],
    )
    gateway = _gateway_for(client)
    monkeypatch.setattr(HostedSourceAcquirer, "acquire", lambda *args: (b"source", ""))

    dispatched: list[tuple[str, str]] = []
    dispatch_attempts = 0

    def fake_schedule(target_id, provider_ref):
        nonlocal dispatch_attempts
        dispatch_attempts += 1
        if dispatch_attempts == 1:
            raise RuntimeError("scheduler unavailable during fallback")
        dispatched.append((str(target_id), provider_ref))

    with patch(
        "simulate.tasks.harness_nudges.schedule_sandbox_stop",
        side_effect=fake_schedule,
    ):
        with pytest.raises(LaunchStopped):
            gateway.launch(job, endpoint_base_url="https://platform.example.com")

        job.refresh_from_db()
        assert job.state == HostedHarnessJob.State.CANCELED
        assert client.delete_calls == 2
        assert client.deleted is False
        assert len(pending_storage.objects) == 1

        # The periodic reaper picks up the durable marker once the scheduler recovers.
        retry_pending_sandbox_stops()
        assert len(dispatched) == 1
        assert dispatched[0][1] == "sbx-reaped"

        with patch(
            "simulate.services.hosted_harness_gateway.HostedHarnessGateway",
            return_value=gateway,
        ):
            result = stop_harness_nudge_sandbox._original_func(*dispatched[0])

        assert result == "stopped"
        assert client.deleted is True
        assert client.delete_calls == 3
        assert pending_storage.objects == {}

        # Once confirmed removed, subsequent sweeps have nothing left to dispatch.
        retry_pending_sandbox_stops()
        assert len(dispatched) == 1


def test_fallback_teardown_reaps_unacknowledged_delete_when_sandbox_still_live(
    organization, monkeypatch, pending_storage
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="fallback-unack-live"
    )
    client = _SandboxClient(
        "sbx-unack",
        on_create=lambda: _fallback_settle(job),
        delete_outcomes=[False, False],
        confirm_deleted_on_falsy=False,
    )
    gateway = _gateway_for(client)
    monkeypatch.setattr(HostedSourceAcquirer, "acquire", lambda *args: (b"source", ""))

    with patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as scheduled:
        with pytest.raises(LaunchStopped):
            gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert client.delete_calls == 2
    assert client.deleted is False
    scheduled.assert_called_once()
    assert scheduled.call_args.args[1] == "sbx-unack"
    assert len(pending_storage.objects) == 1


def test_fallback_teardown_accepts_unacknowledged_delete_when_get_reports_absent(
    organization, monkeypatch, pending_storage
):
    job, _ = create_hosted_job(
        organization, _payload(), idempotency_key="fallback-unack-absent"
    )
    client = _SandboxClient(
        "sbx-gone",
        on_create=lambda: _fallback_settle(job),
        delete_outcomes=[None],
        confirm_deleted_on_falsy=True,
    )
    gateway = _gateway_for(client)
    monkeypatch.setattr(HostedSourceAcquirer, "acquire", lambda *args: (b"source", ""))

    with patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as scheduled:
        with pytest.raises(LaunchStopped):
            gateway.launch(job, endpoint_base_url="https://platform.example.com")

    assert client.delete_calls == 1
    assert client.deleted is True
    scheduled.assert_not_called()
    assert pending_storage.objects == {}


def test_retain_pending_sandbox_stop_writes_marker_without_dispatch_and_never_raises(
    pending_storage, caplog
):
    with patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as scheduled:
        assert retain_pending_sandbox_stop("conv-retain-1", "sbx-retain-1") is True

    scheduled.assert_not_called()
    assert len(pending_storage.objects) == 1

    def _storage_down(*_args, **_kwargs):
        raise RuntimeError("storage unavailable")

    with (
        patch.object(pending_storage, "put_object", side_effect=_storage_down),
        patch("simulate.tasks.harness_nudges.schedule_sandbox_stop") as scheduled,
    ):
        assert retain_pending_sandbox_stop("conv-retain-2", "sbx-retain-2") is False

    scheduled.assert_not_called()
    assert "Could not retain a pending sandbox stop" in caplog.text


def test_retry_pending_sandbox_stops_breaks_on_first_schedule_failure(
    pending_storage, caplog
):
    for index in range(3):
        assert (
            retain_pending_sandbox_stop(f"conv-retry-{index}", f"sbx-retry-{index}")
            is True
        )
    attempts: list[tuple[str, str]] = []

    def _temporal_down(conversation_id, provider_ref):
        attempts.append((str(conversation_id), provider_ref))
        raise TimeoutError("temporal frontend unreachable")

    with patch(
        "simulate.tasks.harness_nudges.schedule_sandbox_stop",
        side_effect=_temporal_down,
    ):
        retry_pending_sandbox_stops()

    assert len(attempts) == 1
    failures = [
        record
        for record in caplog.records
        if "Could not redispatch pending sandbox stop" in record.message
    ]
    assert len(failures) == 1
    assert "skipped=2" in failures[0].message

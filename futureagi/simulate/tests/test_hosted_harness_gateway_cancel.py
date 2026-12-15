"""A user stop: the gateway waits, bounded, for the guest to seal the call in flight and
to exit before deleting the sandbox."""

import logging
import uuid
from types import SimpleNamespace

import pytest
from django.core.cache import cache

from simulate.models import HostedHarnessExecution, HostedHarnessJob
from simulate.services import hosted_harness_gateway as gateway_module
from simulate.services.hosted_harness import create_hosted_job, register_attempt
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.hosted_job_payloads import hosted_job_payload
from simulate.tests.sandbox_reads import answer_read, refuse_read


class _InFlight:
    """Stands in for the in-flight query: answers `exists()` from a script, counting each poll."""

    def __init__(self, answers):
        self.answers = list(answers)
        self.polls = 0

    def filter(self, *_args, **_kwargs):
        return self

    def exists(self):
        self.polls += 1
        return self.answers.pop(0) if len(self.answers) > 1 else self.answers[0]


class _Attempt(SimpleNamespace):
    def refresh_from_db(self, fields=None):
        if self.flip_terminal_after is not None:
            self.flip_terminal_after -= 1
            if self.flip_terminal_after <= 0:
                self.terminal_event_received = True


def _attempt(**fields):
    job = HostedHarnessJob(id=uuid.uuid4(), payload={}, current_attempt_number=1)
    return _Attempt(
        **{
            "id": uuid.uuid4(),
            "job_id": job.id,
            "job": job,
            "terminal_event_received": False,
            "terminal_stage": "canceled",
            "flip_terminal_after": None,
            **fields,
        }
    )


@pytest.fixture
def clock(monkeypatch):
    # `ticks` are run one per fake sleep, after the clock moves: what happens in the
    # guest or the platform while the gateway waits.
    now = {"t": 0.0, "ticks": []}

    def sleep(seconds):
        now["t"] += seconds
        if now["ticks"]:
            now["ticks"].pop(0)()

    monkeypatch.setattr(gateway_module.time, "monotonic", lambda: now["t"])
    monkeypatch.setattr(gateway_module.time, "sleep", sleep)
    # The time a stop signaled the guest is kept by the wall clock, so a retried
    # activity on another worker reads it too.
    monkeypatch.setattr(gateway_module, "_wall_clock", lambda: now["t"])
    cache.clear()
    return now


def _gateway():
    return object.__new__(HostedHarnessGateway)


def test_cancel_waits_for_the_guest_seal_then_deletes(monkeypatch, clock):
    # The receipt lands on the third poll (4 s in): the wait ends there.
    flights = _InFlight([True, True, True, False])
    monkeypatch.setattr(HostedHarnessExecution, "objects", flights)
    _gateway()._await_guest_seal(_attempt())
    assert clock["t"] == 4

    # The guest's terminal event ends the wait too.
    cache.clear()
    clock["t"] = 0.0
    monkeypatch.setattr(HostedHarnessExecution, "objects", _InFlight([True]))
    _gateway()._await_guest_seal(_attempt(flip_terminal_after=2))
    assert clock["t"] == 2


class _Sandbox:
    """A live sandbox as the provider returns it: the cancel signal is written to it and
    run in it, and its guest's entrypoint command reports `exit_code` (None while it runs)."""

    def __init__(self, exit_code=0, order=None):
        self.exit_code = exit_code
        self.order = order if order is not None else []
        self.timeouts = []
        self.polls = 0
        self.fs = SimpleNamespace(
            upload_file=lambda *_args, **_kwargs: None,
            download_file=refuse_read,
        )
        self.process = SimpleNamespace(
            exec=self._exec, get_session_command=self._session_command
        )

    def _exec(self, command, **kwargs):
        self.timeouts.append(kwargs.get("timeout"))
        if (
            read := answer_read(
                {gateway_module._ENTRYPOINT_COMMAND_ID_FILE: b"command-1"}, command
            )
        ) is not None:
            assert kwargs.get("timeout")
            return read
        if "pkill -TERM" in command:
            self.order.append("sigterm")

    def _session_command(self, session_id, command_id, request_timeout=None):
        assert (session_id, command_id) == (
            gateway_module._ENTRYPOINT_SESSION,
            "command-1",
        )
        assert request_timeout
        self.polls += 1
        return SimpleNamespace(exit_code=self.exit_code, status="running")


@pytest.mark.django_db
def test_cancel_seal_runs_after_the_signal_and_before_the_sandbox_is_deleted(
    organization, monkeypatch
):
    # A real stop finds the run's attempt live on its sandbox, with no cleanup recorded yet.
    job, _ = create_hosted_job(
        organization, hosted_job_payload(), idempotency_key="cancel-seal-order"
    )
    register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
    )
    # The guest has already exited: only the order of the steps is under test here.
    sandbox = _Sandbox(exit_code=0)
    gateway = _gateway()
    gateway.client = SimpleNamespace(name="daytona", get=lambda _ref: sandbox)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    order = []
    monkeypatch.setattr(
        gateway, "_await_guest_seal", lambda _attempt, **_kwargs: order.append("seal")
    )
    monkeypatch.setattr(
        gateway,
        "_delete_and_record",
        lambda _attempt, **_kwargs: order.append("delete") or job,
    )

    # A stop on the request path never waits: only the cancel activity does.
    gateway.cancel(job, reason="user_canceled")
    assert order == ["delete"]
    order.clear()
    gateway.cancel(job, reason="user_canceled", await_seal=True)

    assert order == ["seal", "delete"]
    # The signal to the guest is bounded, so a hung guest never holds up the seal and the delete.
    assert sandbox.timeouts and all(sandbox.timeouts)


def _live_attempt(organization, key):
    """A hosted job with a live attempt on its sandbox and no cleanup recorded yet."""
    job, _ = create_hosted_job(organization, hosted_job_payload(), idempotency_key=key)
    attempt = register_attempt(
        job.id,
        endpoint_base_url="https://platform.example.com",
        provider_ref="sandbox-1",
    ).attempt
    return job, attempt


def _stopping_gateway(monkeypatch, clock, sandbox):
    """A gateway whose sandbox deletion records when it ran, at the fake clock's time."""
    gateway = _gateway()
    gateway.client = SimpleNamespace(name="daytona", get=lambda _ref: sandbox)
    monkeypatch.setattr(
        "simulate.services.phone_telephony.cleanup_hosted_phone_rooms", lambda _: None
    )
    deleted = []

    def delete(stopped, **_kwargs):
        sandbox.order.append("delete")
        deleted.append(clock["t"])
        return stopped.job

    monkeypatch.setattr(gateway, "_delete_and_record", delete)
    return gateway, deleted


@pytest.mark.django_db
@pytest.mark.parametrize(
    "receipt_lands", [False, True], ids=["no-call", "last-receipt-in-the-wait"]
)
def test_stop_waits_for_provider_cleanup_with_no_call_in_flight(
    organization, monkeypatch, clock, receipt_lands
):
    from simulate.models import HostedHarnessAttempt

    job, attempt = _live_attempt(organization, f"stop-cleanup-{receipt_lands}")
    sandbox = _Sandbox(exit_code=None)
    gateway, deleted = _stopping_gateway(monkeypatch, clock, sandbox)
    order = sandbox.order

    def receipt():
        order.append("receipt")

    def provider_cleanup():
        # The guest deletes the Vapi or Retell clones it made for the run.
        order.append("provider cleanup")

    def canceled_event():
        order.append("canceled")
        HostedHarnessAttempt.no_workspace_objects.filter(id=attempt.id).update(
            terminal_event_received=True
        )

    def guest_exit():
        order.append("exit")
        sandbox.exit_code = 0

    if receipt_lands:
        # One call is in flight at the stop; its receipt lands on the first poll. A
        # receipt does not prove the guest is done, and neither does the "canceled"
        # stage the platform writes itself.
        monkeypatch.setattr(
            HostedHarnessExecution, "objects", _InFlight([True, True, False])
        )
        clock["ticks"] = [receipt, provider_cleanup, canceled_event, guest_exit]
    else:
        # No call was ever started: nothing is in flight, yet the guest still has
        # provider clones to delete.
        clock["ticks"] = [provider_cleanup, canceled_event, guest_exit]

    gateway.cancel(job, reason="user_canceled", await_seal=True)

    expected = ["sigterm", "provider cleanup", "canceled", "exit", "delete"]
    if receipt_lands:
        expected.insert(1, "receipt")
    assert order == expected
    # The guest exited well inside the window: the sandbox goes when it exits.
    ticks = len(expected) - 2
    assert deleted == [ticks * gateway_module._CANCEL_SEAL_POLL_SECONDS]


@pytest.mark.django_db
def test_stop_deletes_a_guest_that_never_exits_when_the_window_from_sigterm_ends(
    organization, monkeypatch, clock, caplog
):
    job, _attempt = _live_attempt(organization, "stop-never-exits")
    sandbox = _Sandbox(exit_code=None)
    gateway, deleted = _stopping_gateway(monkeypatch, clock, sandbox)

    with caplog.at_level(logging.WARNING):
        gateway.cancel(job, reason="user_canceled", await_seal=True)

    window = gateway_module._GUEST_SHUTDOWN_WINDOW_SECONDS
    assert window == 120
    assert deleted == [window]
    assert sandbox.order == ["sigterm", "delete"]
    assert "hosted_cancel_guest_exit_timeout" in caplog.text


class _ActivityTimedOut(BaseException):
    """The cancel activity ends mid-wait, as on its start-to-close timeout."""


@pytest.mark.django_db
def test_a_retried_stop_continues_the_window_from_the_first_sigterm(
    organization, monkeypatch, clock
):
    job, _attempt = _live_attempt(organization, "stop-retried")
    sandbox = _Sandbox(exit_code=None)
    gateway, deleted = _stopping_gateway(monkeypatch, clock, sandbox)

    def time_out():
        raise _ActivityTimedOut()

    # The first activity ends 50 s after its SIGTERM, before the guest exits.
    clock["ticks"] = [lambda: None] * 24 + [time_out]
    with pytest.raises(_ActivityTimedOut):
        gateway.cancel(job, reason="user_canceled", await_seal=True)
    assert clock["t"] == 50 and deleted == []

    # The retry waits out what is left of that window, not a new one, and not nothing.
    gateway.cancel(job, reason="user_canceled", await_seal=True)
    assert deleted == [gateway_module._GUEST_SHUTDOWN_WINDOW_SECONDS]

    # A retry after the window ended deletes at once.
    sandbox.order.clear()
    gateway.cancel(job, reason="user_canceled", await_seal=True)
    assert deleted[-1] == gateway_module._GUEST_SHUTDOWN_WINDOW_SECONDS
    assert sandbox.order == ["sigterm", "delete"]


@pytest.mark.django_db
def test_a_stop_on_the_request_path_never_waits_for_the_guest(
    organization, monkeypatch, clock
):
    job, _attempt = _live_attempt(organization, "stop-request-path")
    sandbox = _Sandbox(exit_code=None)
    gateway, deleted = _stopping_gateway(monkeypatch, clock, sandbox)

    gateway.cancel(job, reason="user_canceled")

    assert deleted == [0.0]
    assert sandbox.polls == 0


def test_cancel_deletes_after_the_seal_timeout(monkeypatch, clock, caplog, settings):
    settings.HARNESS_CANCEL_SEAL_SECONDS = 0.1
    monkeypatch.setattr(HostedHarnessExecution, "objects", _InFlight([True]))
    # `terminal_stage == "canceled"` alone (set by cancel itself) never ends the wait.
    with caplog.at_level(logging.WARNING):
        _gateway()._await_guest_seal(_attempt())
    assert "hosted_cancel_seal_timeout" in caplog.text


def test_the_receipt_wait_ends_at_once_with_no_call_in_flight(monkeypatch, clock):
    # Only the receipt wait: with no call in flight the stop still waits for the guest
    # to exit (test_stop_waits_for_provider_cleanup_with_no_call_in_flight).
    flights = _InFlight([False])
    monkeypatch.setattr(HostedHarnessExecution, "objects", flights)
    _gateway()._await_guest_seal(_attempt())
    assert (flights.polls, clock["t"]) == (1, 0.0)


def test_the_receipt_wait_ends_at_the_deadline_it_is_given(monkeypatch, clock):
    # A retried stop hands the receipt wait what is left of the first SIGTERM's window.
    clock["t"] = 30.0
    monkeypatch.setattr(HostedHarnessExecution, "objects", _InFlight([True]))
    _gateway()._await_guest_seal(_attempt(), deadline=36.0)
    assert clock["t"] == 36.0


def test_the_stop_still_gets_its_window_when_the_cache_is_down(monkeypatch, clock):
    class Down:
        def get(self, *_args, **_kwargs):
            raise ConnectionError("cache down")

        add = set = get

    monkeypatch.setattr(gateway_module, "cache", Down())
    clock["t"] = 70.0
    # Without the cache the SIGTERM time cannot be kept: the window runs from now,
    # instead of being skipped.
    assert _gateway()._since_cancel_signal(_attempt()) == 0.0


@pytest.mark.django_db
def test_stop_closes_a_run_whose_sandbox_never_started_with_no_sandbox_provider_configured(
    organization, monkeypatch, caplog
):
    from simulate.models import HostedHarnessJob
    from simulate.services.hosted_harness import HostedHarnessError
    from simulate.services.hosted_sandbox import SandboxProviderConfigurationError

    def unconfigured():
        raise SandboxProviderConfigurationError("DAYTONA_API_KEY is required")

    monkeypatch.setattr(gateway_module, "get_sandbox_provider", unconfigured)
    job, _ = create_hosted_job(
        organization, hosted_job_payload(), idempotency_key="cancel-no-provider"
    )

    # Anything that needs a sandbox still refuses up front.
    with (
        caplog.at_level("WARNING", logger="simulate.hosted_harness_gateway"),
        pytest.raises(HostedHarnessError) as raised,
    ):
        HostedHarnessGateway()
    assert raised.value.code == "sandbox_provider_not_configured"
    assert raised.value.status_code == 503
    assert "configured sandbox provider" in raised.value.message
    assert "DAYTONA_API_KEY is required" in caplog.text

    canceled = HostedHarnessGateway(require_provider=False).cancel(
        job, reason="user_canceled"
    )
    assert (canceled.state, canceled.cancel_reason) == (
        HostedHarnessJob.State.CANCELED,
        "user_canceled",
    )


@pytest.mark.django_db
def test_stop_closes_a_run_whose_attempt_never_made_a_sandbox_with_no_sandbox_provider_configured(
    organization, monkeypatch
):
    from datetime import timedelta

    from django.utils import timezone

    from simulate.models import HostedHarnessAttempt, HostedHarnessJob
    from simulate.services.hosted_sandbox import SandboxProviderConfigurationError

    def unconfigured():
        raise SandboxProviderConfigurationError("DAYTONA_API_KEY is required")

    monkeypatch.setattr(gateway_module, "get_sandbox_provider", unconfigured)
    job, _ = create_hosted_job(
        organization, hosted_job_payload(), idempotency_key="cancel-no-provider-attempt"
    )
    # An attempt the platform recorded, with no sandbox behind it yet.
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=job.current_attempt_number,
        token_hash="t" * 64,
        fence_hash="f" * 64,
        expires_at=timezone.now() + timedelta(hours=1),
    )

    canceled = HostedHarnessGateway(require_provider=False).cancel(
        job, reason="user_canceled"
    )

    attempt.refresh_from_db()
    assert attempt.cleanup_verified_at is not None
    assert (canceled.state, canceled.cancel_reason) == (
        HostedHarnessJob.State.CANCELED,
        "user_canceled",
    )

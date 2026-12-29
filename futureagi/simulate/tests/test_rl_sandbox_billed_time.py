"""The sandbox time an RL session is billed: that of the sandbox that served it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest
import requests
from django.utils import timezone

from simulate.models import RlSession, SandboxSlot
from simulate.services import rl_sessions
from simulate.services.hosted_sandbox import SandboxCapacityError, SandboxProviderError
from simulate.tests.test_rl_front_door import (
    FakeSandbox,
    _call,
    _create,
    _open,
    _Response,
)
from simulate.tests.test_rl_front_door import provider as provider
from simulate.tests.test_rl_front_door import versioning_on as versioning_on

pytestmark = [pytest.mark.django_db, pytest.mark.requires_ee]

VCPU, RAM_GIB = 4, 8
EPISODE = {"split": "train", "index": 0}


@pytest.fixture
def clock(monkeypatch):
    """The time of the test: it passes only when the test or a sleep says so."""
    now = [datetime(2026, 12, 14, 9, 0, tzinfo=UTC)]

    def pass_time(seconds):
        now[0] += timedelta(seconds=seconds)

    monkeypatch.setattr(timezone, "now", lambda: now[0])
    monkeypatch.setattr(rl_sessions.time, "sleep", pass_time)
    return pass_time


@pytest.fixture
def billed(monkeypatch, settings):
    """The sandbox usage events sent, as (type, amount, id)."""
    from ee.usage.services import emitter

    settings.ALK_E2B_TEMPLATE_CPU_UNITS = VCPU
    settings.ALK_E2B_TEMPLATE_MEMORY_MB = RAM_GIB * 1024
    events = []

    def emit(event):
        if str(event.event_type).startswith("sandbox_"):
            events.append((str(event.event_type), event.amount, event.event_id))

    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    monkeypatch.setattr(emitter, "emit", emit)
    return events


def _amounts(seconds):
    return [
        ("sandbox_vcpu_seconds", pytest.approx(seconds * VCPU)),
        ("sandbox_ram_gib_seconds", pytest.approx(seconds * RAM_GIB)),
    ]


def _sent(billed):
    return [(event_type, amount) for event_type, amount, _id in billed]


def _unanswered_boots(monkeypatch, clock, times):
    """The next sandboxes do not answer within the ready timeout."""
    waited = rl_sessions._wait_until_up
    left = [times]

    def wait(preview):
        if left[0]:
            left[0] -= 1
            clock(rl_sessions._READY_TIMEOUT_SECONDS)
            raise rl_sessions._BootTimedOut(
                "sandbox_not_ready", "never answered", status_code=503
            )
        return waited(preview)

    monkeypatch.setattr(rl_sessions, "_wait_until_up", wait)


def _wait_for_capacity(monkeypatch, provider, seconds):
    """The provider refuses the first sandbox and asks to come back later."""
    create = provider.create
    refused = []

    def limited(spec, *, timeout):
        if not refused:
            refused.append(1)
            raise SandboxCapacityError("rate limited", retry_after_seconds=seconds)
        return create(spec, timeout=timeout)

    monkeypatch.setattr(provider, "create", limited)
    monkeypatch.setattr("random.uniform", lambda _low, high: high)


def _boot(trainer):
    sid = _open(trainer)
    _call(trainer, "post", "/create", sid, EPISODE)
    return RlSession.no_workspace_objects.get(id=sid)


def _close(trainer, session):
    _call(trainer, "post", "/delete_session", str(session.id))
    rl_sessions.sweep_sessions()
    session.refresh_from_db()
    assert session.sandbox_deleted_at is not None


def test_a_retried_boot_leaves_the_charge_to_the_sandbox_that_served(
    trainer, lock, provider, monkeypatch, clock, billed
):
    _unanswered_boots(monkeypatch, clock, 1)

    session = _boot(trainer)
    assert (session.state, session.provider_ref) == (RlSession.State.READY, "sbx-1")
    assert billed == []
    clock(7200)
    _close(trainer, session)

    # One charge, for the two hours of the second sandbox alone.
    assert _sent(billed) == _amounts(7200)
    assert len({event_id for *_event, event_id in billed}) == 2
    rl_sessions.sweep_sessions()
    assert len(billed) == 2


def test_the_wait_for_capacity_is_not_sandbox_time(
    trainer, lock, provider, monkeypatch, clock, billed
):
    _wait_for_capacity(monkeypatch, provider, 480)

    session = _boot(trainer)
    assert session.state == RlSession.State.READY
    assert timezone.now() - session.boot_started_at >= timedelta(seconds=480)
    clock(600)
    _close(trainer, session)

    assert _sent(billed) == _amounts(600)


def _no_isolation(monkeypatch, clock):
    def health(preview):
        clock(60)
        return {"isolation": "none"}

    monkeypatch.setattr(rl_sessions, "_wait_until_up", health)


def _never_answers(monkeypatch, clock):
    _unanswered_boots(monkeypatch, clock, 99)


@pytest.mark.parametrize(
    ("fault", "code"),
    [
        (_no_isolation, "sandbox_isolation_unavailable"),
        (_never_answers, "sandbox_not_ready"),
    ],
)
def test_a_session_the_platform_failed_to_boot_is_free(
    trainer, lock, provider, monkeypatch, clock, billed, fault, code
):
    fault(monkeypatch, clock)

    session = _boot(trainer)

    assert session.failure is not None
    assert (session.state, session.failure["code"]) == (RlSession.State.FAILED, code)
    assert provider.sandboxes == {}
    assert billed == []


def test_a_sandbox_that_cannot_be_staged_is_free(
    trainer, lock, provider, monkeypatch, clock, billed
):
    create = provider.create

    def unstageable(spec, *, timeout):
        sandbox = create(spec, timeout=timeout)

        def exec_(command, timeout=None):
            clock(60)
            return SimpleNamespace(exit_code=1, result="")

        sandbox.process.exec = exec_
        return sandbox

    monkeypatch.setattr(provider, "create", unstageable)

    session = _boot(trainer)

    assert session.failure is not None
    assert session.failure["code"] == "sandbox_stage_failed"
    assert billed == []


def _provider_fails_at(monkeypatch, provider, clock, step):
    """The provider makes each sandbox, then answers ``step`` with a 500 after a minute."""

    def fail(*_args, **_kwargs):
        clock(60)
        raise SandboxProviderError("internal error", status_code=500)

    if step == "create_preview_url":
        monkeypatch.setattr(provider, step, fail)
        return
    create = provider.create

    def failing(spec, *, timeout):
        sandbox = create(spec, timeout=timeout)
        setattr(sandbox.fs if step == "upload_file" else sandbox.process, step, fail)
        return sandbox

    monkeypatch.setattr(provider, "create", failing)


@pytest.mark.parametrize(
    "step",
    ["upload_file", "exec", "execute_session_command", "create_preview_url"],
)
def test_a_provider_error_before_the_environment_is_asked_to_serve_is_free(
    trainer, lock, provider, monkeypatch, clock, billed, step
):
    _provider_fails_at(monkeypatch, provider, clock, step)

    session = _boot(trainer)

    assert session.failure is not None
    assert (session.state, session.failure["code"]) == (
        RlSession.State.FAILED,
        "sandbox_start_failed",
    )
    assert provider.deleted == ["sbx-0", "sbx-1", "sbx-2"]
    assert billed == []


def test_a_failed_boot_stays_free_when_the_sweep_deletes_its_sandbox(
    trainer, lock, provider, monkeypatch, clock, billed
):
    _provider_fails_at(monkeypatch, provider, clock, "upload_file")
    provider.fail_delete = True
    session = _boot(trainer)
    assert (session.state, session.sandbox_deleted_at) == (RlSession.State.FAILED, None)

    provider.fail_delete = False
    clock(3600)
    rl_sessions.sweep_sessions()

    session.refresh_from_db()
    assert session.sandbox_deleted_at is not None
    assert billed == []


@pytest.mark.parametrize("last", ["platform", "environment"])
def test_the_last_sandbox_of_a_boot_decides_whether_it_is_billed(
    trainer, lock, provider, monkeypatch, clock, billed, last
):
    """One boot of the three hangs in the environment, the other fails at the provider."""
    handle = FakeSandbox.handle
    preview = provider.create_preview_url
    faults = ["environment", "platform"]
    if last == "environment":
        faults.reverse()
    faults.insert(0, "platform")

    def preview_or_fail(*args, **kwargs):
        if faults[0] == "platform":
            faults.pop(0)
            clock(60)
            raise SandboxProviderError("internal error", status_code=500)
        return preview(*args, **kwargs)

    def hanging(self, method, url, headers, body):
        if url.endswith("/rl/serve"):
            faults.pop(0)
            clock(120)
            raise requests.ReadTimeout("the environment does not come up")
        return handle(self, method, url, headers, body)

    monkeypatch.setattr(provider, "create_preview_url", preview_or_fail)
    monkeypatch.setattr(FakeSandbox, "handle", hanging)

    session = _boot(trainer)

    assert (session.state, faults) == (RlSession.State.FAILED, [])
    assert _sent(billed) == ([] if last == "platform" else _amounts(120))


def test_use_before_a_lost_sandbox_is_billed(
    trainer, lock, provider, monkeypatch, clock, billed
):
    _wait_for_capacity(monkeypatch, provider, 480)
    session = _boot(trainer)
    assert _create(trainer, str(session.id), EPISODE).status_code == 200
    for _call_number in range(12):
        clock(300)
        assert _call(trainer, "post", "/ping", str(session.id)).status_code == 200
    provider.sandboxes.clear()
    monkeypatch.setattr(
        rl_sessions.requests, "request", lambda *a, **kw: _Response(502, b"edge")
    )

    assert _call(trainer, "get", "/prompt", str(session.id)).status_code == 410
    rl_sessions.sweep_sessions()

    session = RlSession.no_workspace_objects.get(id=session.id)
    assert session.failure is not None
    assert session.failure["code"] == "sandbox_lost"
    assert _sent(billed) == _amounts(3600)


def test_a_sandbox_that_refuses_to_serve_the_environment_is_billed(
    trainer, lock, provider, monkeypatch, clock, billed
):
    def refusal(_request):
        clock(90)
        return "the agent does not start"

    provider.serve_refusal = refusal
    _wait_for_capacity(monkeypatch, provider, 480)

    session = _boot(trainer)

    assert session.failure is not None
    assert session.failure["code"] == "sandbox_serve_failed"
    assert _sent(billed) == _amounts(90)


@pytest.mark.parametrize(
    ("hangs", "code", "seconds"),
    [
        # The last sandbox of a boot that is tried again after each hang.
        (120, "sandbox_start_failed", 120),
        # One sandbox, until the sweep ends the boot.
        (rl_sessions.BOOT_SECONDS + 1, "sandbox_start_timed_out", 901),
    ],
)
def test_a_sandbox_whose_environment_hangs_while_it_starts_is_billed(
    trainer, lock, provider, monkeypatch, clock, billed, hangs, code, seconds
):
    handle = FakeSandbox.handle

    def hanging(self, method, url, headers, body):
        if url.endswith("/rl/serve"):
            clock(hangs)
            rl_sessions.sweep_sessions()
            raise requests.ReadTimeout("the environment does not come up")
        return handle(self, method, url, headers, body)

    monkeypatch.setattr(FakeSandbox, "handle", hanging)

    session = _boot(trainer)

    assert session.failure is not None
    assert (session.state, session.failure["code"]) == (RlSession.State.FAILED, code)
    assert provider.sandboxes == {}
    assert _sent(billed) == _amounts(seconds)


def test_a_session_without_a_slot_is_measured_from_its_claim(
    trainer, lock, provider, clock, billed
):
    session = _boot(trainer)
    SandboxSlot.no_workspace_objects.filter(owner_id=str(session.id)).delete()
    clock(600)
    _close(trainer, session)

    assert _sent(billed) == _amounts(600)

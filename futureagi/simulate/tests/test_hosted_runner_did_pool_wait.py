"""Unit tests for DID pool exhaustion wait/retry in hosted_runner."""

from __future__ import annotations

import asyncio
import json
from types import SimpleNamespace

import pytest
from temporalio.exceptions import ApplicationError

from simulate.temporal.activities import hosted_runner as hr


def test_is_did_pool_exhausted_distinguishes_capacity_from_config_errors() -> None:
    assert hr._is_did_pool_exhausted(b'{"code": "pool_exhausted"}') is True
    assert hr._is_did_pool_exhausted(b'{"error": "no_free_slot"}') is True
    assert hr._is_did_pool_exhausted(b"Error: DID pool exhausted for region") is True
    assert hr._is_did_pool_exhausted(b"No available DID slots right now") is True

    assert hr._is_did_pool_exhausted(b'{"code": "auth_failed"}') is False
    assert hr._is_did_pool_exhausted(b"FileNotFoundError: missing script") is False
    assert hr._is_did_pool_exhausted(b"") is False


def test_originator_waits_and_succeeds_after_transient_pool_exhaustion(
    monkeypatch,
) -> None:
    attempts = 0
    heartbeats: list[object] = []
    sleeps: list[float] = []
    slot = {"slot_id": "slot-1", "did": "+15551234567", "run_id": "job-1"}

    async def _acquire(
        job_id: str, run_seconds: int, *, raise_on_exhausted: bool = False
    ):
        nonlocal attempts
        attempts += 1
        if attempts < 3:
            if raise_on_exhausted:
                raise hr._DidPoolExhaustedError("pool exhausted")
            return None
        return slot

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
    monkeypatch.setattr(hr.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: heartbeats.append(a))
    monkeypatch.setenv("ALK_DID_POOL_WAIT_MAX_SECONDS", "30")
    monkeypatch.setenv("ALK_DID_POOL_POLL_BASE_SECONDS", "1")
    monkeypatch.setenv("ALK_DID_POOL_POLL_MAX_SECONDS", "4")

    got = asyncio.run(hr._acquire_did_slot_with_wait("job-1", 600, originator="retell"))

    assert got == slot
    assert attempts == 3
    assert len(heartbeats) == 2
    assert len(sleeps) == 2


def test_originator_unconfigured_lease_returns_none_immediately_without_waiting(
    monkeypatch,
) -> None:
    calls = 0
    sleeps: list[float] = []

    async def _acquire(
        job_id: str, run_seconds: int, *, raise_on_exhausted: bool = False
    ):
        nonlocal calls
        calls += 1
        return None

    async def _fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)

    monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
    monkeypatch.setattr(hr.asyncio, "sleep", _fake_sleep)

    got = asyncio.run(hr._acquire_did_slot_with_wait("job-2", 600, originator="vapi"))
    assert got is None
    assert calls == 1
    assert sleeps == []


def test_originator_bounded_pool_exhaustion_raises_retryable_capacity_error(
    monkeypatch,
) -> None:
    async def _always_exhausted(
        job_id: str, run_seconds: int, *, raise_on_exhausted: bool = False
    ):
        if raise_on_exhausted:
            raise hr._DidPoolExhaustedError("pool exhausted")
        return None

    async def _fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(hr, "_acquire_did_slot", _always_exhausted)
    monkeypatch.setattr(hr.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
    monkeypatch.setenv("ALK_DID_POOL_WAIT_MAX_SECONDS", "0")

    with pytest.raises(ApplicationError) as exc_info:
        asyncio.run(hr._acquire_did_slot_with_wait("job-3", 600, originator="retell"))

    assert exc_info.value.type == "did_pool_exhausted"
    assert exc_info.value.non_retryable is False


def test_non_originator_sip_run_does_not_wait_on_pool_exhaustion(monkeypatch) -> None:
    seen_flag: list[bool] = []

    async def _acquire(
        job_id: str, run_seconds: int, *, raise_on_exhausted: bool = False
    ):
        seen_flag.append(raise_on_exhausted)
        return None

    monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)

    got = asyncio.run(hr._acquire_did_slot_with_wait("job-4", 600, originator=None))
    assert got is None
    assert seen_flag == [False]


def test_acquire_did_slot_raises_exhausted_only_when_requested(monkeypatch) -> None:
    class _FakeProc:
        returncode = 1

        async def communicate(self):
            return (json.dumps({"code": "pool_exhausted"}).encode(), b"")

    async def _fake_exec(*args, **kwargs):
        return _FakeProc()

    monkeypatch.setenv("ALK_SIM_SLOT_LEASE_SCRIPT", "/usr/local/bin/lease.py")
    monkeypatch.setattr(hr.asyncio, "create_subprocess_exec", _fake_exec)
    monkeypatch.setattr(
        hr,
        "_did_lease_environment",
        lambda: {},
    )
    monkeypatch.setattr(
        hr.activity,
        "logger",
        SimpleNamespace(warning=lambda *a, **k: None),
    )

    assert asyncio.run(hr._acquire_did_slot("job-5", 600)) is None

    with pytest.raises(hr._DidPoolExhaustedError):
        asyncio.run(hr._acquire_did_slot("job-5", 600, raise_on_exhausted=True))


@pytest.mark.parametrize(
    ("originator", "wait", "raises_on_exhausted"),
    [(None, False, False), (None, True, True), ("retell", False, True)],
)
def test_wait_passes_non_default_carrier_to_every_acquire(
    monkeypatch, originator, wait, raises_on_exhausted
) -> None:
    seen: list[dict[str, object]] = []
    slot = {"slot_id": "slot-1", "did": "+15551234567", "run_id": "job-5"}

    async def _acquire(
        job_id: str,
        run_seconds: int,
        *,
        raise_on_exhausted: bool = False,
        provider: str = "twilio",
    ):
        seen.append({"provider": provider, "raise": raise_on_exhausted})
        return slot

    monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)

    got = asyncio.run(
        hr._acquire_did_slot_with_wait(
            "job-5", 600, originator=originator, provider="telnyx", wait=wait
        )
    )

    assert got == slot
    assert seen == [{"provider": "telnyx", "raise": raises_on_exhausted}]


def test_carrier_wait_without_originator_times_out_retryable(monkeypatch) -> None:
    async def _acquire(
        job_id: str,
        run_seconds: int,
        *,
        raise_on_exhausted: bool = False,
        provider: str = "twilio",
    ):
        assert provider == "telnyx"
        assert raise_on_exhausted is True
        raise hr._DidPoolExhaustedError("pool exhausted")

    async def _fake_sleep(seconds: float) -> None:
        return None

    monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)
    monkeypatch.setattr(hr.asyncio, "sleep", _fake_sleep)
    monkeypatch.setattr(hr.activity, "heartbeat", lambda *a, **k: None)
    monkeypatch.setenv("ALK_DID_POOL_WAIT_MAX_SECONDS", "0")

    with pytest.raises(ApplicationError) as excinfo:
        asyncio.run(
            hr._acquire_did_slot_with_wait(
                "job-7", 600, originator=None, provider="telnyx", wait=True
            )
        )
    assert excinfo.value.type == "did_pool_exhausted"
    assert excinfo.value.non_retryable is False
    assert "telnyx carrier" in str(excinfo.value)


def test_wait_does_not_drop_carrier_for_a_stub_without_it(monkeypatch) -> None:
    # A lease callable that cannot take the carrier must fail loudly, never
    # lease from the default carrier's pool.
    async def _acquire(job_id: str, run_seconds: int):  # pragma: no cover
        raise AssertionError("must not be called without the carrier")

    monkeypatch.setattr(hr, "_acquire_did_slot", _acquire)

    with pytest.raises(TypeError):
        asyncio.run(
            hr._acquire_did_slot_with_wait(
                "job-6", 600, originator="retell", provider="telnyx"
            )
        )

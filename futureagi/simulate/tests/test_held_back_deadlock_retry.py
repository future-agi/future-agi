"""Regression tests for bounded 40P01 deadlock retry on held-back read marking."""

from __future__ import annotations

from types import SimpleNamespace
from uuid import uuid4

import pytest
from django.db import OperationalError

from simulate.selectors import agent_fix_outside
from simulate.selectors.held_back import HELD_BACK_METADATA_KEY
from simulate.services import harness_verify


def _deadlock_error(code: str = "40P01") -> OperationalError:
    class _Cause(Exception):
        pgcode = code

    exc = OperationalError(f"deadlock detected ({code})")
    exc.__cause__ = _Cause(f"SQLSTATE {code}")
    return exc


class _NoOpAtomic:
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        return False


def _patch_non_atomic_connection(monkeypatch):
    monkeypatch.setattr(
        harness_verify.transaction,
        "get_connection",
        lambda: SimpleNamespace(in_atomic_block=False),
    )
    monkeypatch.setattr(harness_verify.transaction, "atomic", lambda: _NoOpAtomic())
    monkeypatch.setattr(harness_verify.time, "sleep", lambda _s: None)


def test_stored_retries_40p01_deadlock_and_persists_read_keys(monkeypatch):
    _patch_non_atomic_connection(monkeypatch)
    env_id = uuid4()
    suite_id = uuid4()
    saved_payloads: list[dict] = []

    class _LockedEnv:
        def __init__(self) -> None:
            self.id = env_id
            self.suite_version_id = suite_id
            self.environment_version_id = None
            self.payload: dict = {
                "metadata": {
                    HELD_BACK_METADATA_KEY: {
                        "suite_version_id": str(suite_id),
                        "scenario_keys": ["s_hidden"],
                        "seen_keys": ["s_visible"],
                        "read_keys": [],
                        "locked_version_id": None,
                    }
                }
            }

        def save(self, update_fields=None):
            saved_payloads.append(dict(self.payload))

    attempts = {"count": 0}
    locked_env = _LockedEnv()

    class _QuerySet:
        def get(self, *, id):
            assert id == env_id
            attempts["count"] += 1
            if attempts["count"] == 1:
                raise _deadlock_error("40P01")
            return locked_env

    monkeypatch.setattr(
        harness_verify.HostedHarnessJob.no_workspace_objects,
        "select_for_update",
        lambda: _QuerySet(),
    )
    monkeypatch.setattr(harness_verify, "_pair_lock", lambda _env: None)
    monkeypatch.setattr(
        harness_verify, "_permanent_test_keys", lambda _env: frozenset()
    )

    env = SimpleNamespace(
        id=env_id,
        suite_version_id=suite_id,
        environment_version_id=None,
        payload=dict(locked_env.payload),
    )

    result = harness_verify.read_held_back(env)
    assert attempts["count"] == 2
    assert result is not None
    assert result.read_keys == ("s_visible",)
    assert len(saved_payloads) == 1
    assert saved_payloads[0]["metadata"][HELD_BACK_METADATA_KEY]["read_keys"] == [
        "s_visible"
    ]
    assert env.payload["metadata"][HELD_BACK_METADATA_KEY]["read_keys"] == ["s_visible"]


def test_stored_fails_closed_when_40p01_exhausts_retries(monkeypatch):
    _patch_non_atomic_connection(monkeypatch)
    attempts = {"count": 0}

    class _AlwaysDeadlockQuerySet:
        def get(self, *, id):
            attempts["count"] += 1
            raise _deadlock_error("40P01")

    monkeypatch.setattr(
        harness_verify.HostedHarnessJob.no_workspace_objects,
        "select_for_update",
        lambda: _AlwaysDeadlockQuerySet(),
    )

    env = SimpleNamespace(id=uuid4(), suite_version_id=uuid4(), payload={})
    with pytest.raises(OperationalError, match="40P01"):
        harness_verify._stored(env, frozenset(), read=True)

    assert attempts["count"] == harness_verify._DEADLOCK_MAX_ATTEMPTS


def test_stored_fails_closed_immediately_on_non_deadlock_operational_error(monkeypatch):
    _patch_non_atomic_connection(monkeypatch)
    attempts = {"count": 0}

    class _LockNotAvailableQuerySet:
        def get(self, *, id):
            attempts["count"] += 1
            raise _deadlock_error("55P03")

    monkeypatch.setattr(
        harness_verify.HostedHarnessJob.no_workspace_objects,
        "select_for_update",
        lambda: _LockNotAvailableQuerySet(),
    )

    env = SimpleNamespace(id=uuid4(), suite_version_id=uuid4(), payload={})
    with pytest.raises(OperationalError, match="55P03"):
        harness_verify._stored(env, frozenset(), read=True)

    assert attempts["count"] == 1


def test_read_then_mark_retries_outer_atomic_block_on_40p01_and_fails_closed(
    monkeypatch,
):
    _patch_non_atomic_connection(monkeypatch)
    monkeypatch.setattr(agent_fix_outside.transaction, "atomic", lambda: _NoOpAtomic())
    monkeypatch.setattr(
        agent_fix_outside, "previewed_readable", lambda _req, _env: frozenset({"a"})
    )

    calls = {"count": 0}

    def _flaky_cases_readable(_req, _env):
        calls["count"] += 1
        if calls["count"] == 1:
            raise _deadlock_error("40P01")
        return frozenset({"a"})

    monkeypatch.setattr(agent_fix_outside, "cases_readable", _flaky_cases_readable)

    served = agent_fix_outside.read_then_mark(
        object(), object(), lambda readable: ("ok", readable)
    )
    assert calls["count"] == 2
    assert served == ("ok", frozenset({"a"}))

    # Persistent 40P01 still fails closed after bounded retries.
    always_calls = {"count": 0}

    def _always_deadlock(_req, _env):
        always_calls["count"] += 1
        raise _deadlock_error("40P01")

    monkeypatch.setattr(agent_fix_outside, "cases_readable", _always_deadlock)
    with pytest.raises(OperationalError, match="40P01"):
        agent_fix_outside.read_then_mark(object(), object(), lambda _r: "never")
    assert always_calls["count"] == harness_verify._DEADLOCK_MAX_ATTEMPTS


def test_retry_on_deadlock_does_not_retry_inside_outer_atomic_block(monkeypatch):
    monkeypatch.setattr(
        harness_verify.transaction,
        "get_connection",
        lambda: SimpleNamespace(in_atomic_block=True),
    )
    attempts = {"count": 0}

    def _op():
        attempts["count"] += 1
        raise _deadlock_error("40P01")

    with pytest.raises(OperationalError, match="40P01"):
        harness_verify.retry_on_deadlock(_op)
    assert attempts["count"] == 1

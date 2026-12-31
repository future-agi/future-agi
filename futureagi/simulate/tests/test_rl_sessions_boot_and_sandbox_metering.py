"""Tests for OME-2209 (RL tools discovery negative cache on boot exception)
and OME-1601 (one sandbox_vcpu_seconds + sandbox_ram_gib_seconds event set per RL session)."""

from __future__ import annotations

from contextlib import nullcontext
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import patch
from uuid import NAMESPACE_URL, uuid4, uuid5

import pytest

from simulate.services import rl_sessions


def test_boot_exception_negative_caches_and_returns_terminal_non_retryable_error(
    monkeypatch,
):
    rl_sessions._TOOLS_NEGATIVE_FALLBACK.clear()
    playable = SimpleNamespace(
        lock=None,
        environment_release=None,
        suite_release=None,
        public_name=f"broken-env-{uuid4().hex[:6]}",
        name="broken-env",
    )
    fake_session = SimpleNamespace(id=uuid4(), provider_ref="sbx-broken")
    closed = []

    fake_lock_mgr = SimpleNamespace(lock=lambda *a, **kw: nullcontext())
    monkeypatch.setattr(
        rl_sessions, "get_distributed_lock_manager", lambda: fake_lock_mgr
    )
    monkeypatch.setattr(rl_sessions, "_cache_get", lambda _k: None)
    monkeypatch.setattr(rl_sessions, "_cache_set", lambda *_a, **_kw: None)
    monkeypatch.setattr(rl_sessions, "_cache_delete", lambda *_a, **_kw: None)
    monkeypatch.setattr(rl_sessions, "open_session_for", lambda *a, **kw: fake_session)
    monkeypatch.setattr(
        rl_sessions,
        "ensure_booting",
        lambda _s: (_ for _ in ()).throw(RuntimeError("image pull failed")),
    )
    monkeypatch.setattr(rl_sessions, "close_session", closed.append)
    monkeypatch.setattr(rl_sessions.Playable, "of", staticmethod(lambda _x: playable))

    # Simulate run_tools_discovery catching boot exception via direct negative cache write.
    rl_sessions._set_tools_negative(
        playable,
        {
            "kind": "boot_failed",
            "code": "sandbox_boot_failed",
            "message": "sandbox boot failed (RuntimeError): image pull failed",
            "retryable": False,
        },
    )

    with pytest.raises(rl_sessions.HostedHarnessError) as exc_info:
        rl_sessions._cached_or_negative(playable, "ors")
    assert exc_info.value.status_code == 502
    assert exc_info.value.code == "sandbox_boot_failed"


def test_rl_session_emits_one_sandbox_vcpu_and_ram_event_set(monkeypatch):
    monkeypatch.setattr(rl_sessions, "is_oss", lambda: False)
    emitted = []
    boot_ts = datetime(2026, 12, 13, 18, 0, 0, tzinfo=UTC)
    del_ts = boot_ts + timedelta(seconds=120)
    session = SimpleNamespace(
        id=uuid4(),
        organization_id=uuid4(),
        workspace_id=uuid4(),
        provider_ref="sbx-rl-1",
        boot_started_at=boot_ts,
        created_at=boot_ts,
        sandbox_vcpu=4,
        sandbox_ram_gib=8,
    )
    with patch("ee.usage.services.emitter.emit", side_effect=emitted.append):
        count = rl_sessions._emit_rl_sandbox_runtime_events(session, deleted_at=del_ts)

    assert count == 2
    by_type = {str(getattr(e.event_type, "value", e.event_type)): e for e in emitted}
    assert set(by_type) == {"sandbox_vcpu_seconds", "sandbox_ram_gib_seconds"}
    assert by_type["sandbox_vcpu_seconds"].properties["workspace_id"] == str(
        session.workspace_id
    )
    assert by_type["sandbox_ram_gib_seconds"].properties["workspace_id"] == str(
        session.workspace_id
    )
    assert by_type["sandbox_vcpu_seconds"].amount == pytest.approx(480.0)
    assert by_type["sandbox_ram_gib_seconds"].amount == pytest.approx(960.0)
    assert by_type["sandbox_vcpu_seconds"].event_id == str(
        uuid5(NAMESPACE_URL, f"rl-sandbox:{session.id}:sandbox_vcpu_seconds")
    )
    assert by_type["sandbox_ram_gib_seconds"].event_id == str(
        uuid5(NAMESPACE_URL, f"rl-sandbox:{session.id}:sandbox_ram_gib_seconds")
    )

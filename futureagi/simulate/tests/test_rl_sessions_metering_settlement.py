"""Tests for RL session interrupted metering settlement and bind log-storage check."""

from __future__ import annotations

from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import MagicMock, patch
from uuid import uuid4

from simulate.services import rl_gateway_metering, rl_sessions


def _make_session(**overrides):
    defaults = {
        "id": uuid4(),
        "organization_id": uuid4(),
        "provider_ref": "sbx-123",
        "sandbox_deleted_at": None,
        "finished_at": None,
        "test_evaluation_id": None,
        "metering_gateway_key_id": "gk-rlm-0001",
        "metering_settled_at": None,
        "grading": {"customer_spoke": True},
        "moves": [{"turn": 1}],
        "failure": None,
        "cancel_reason": "",
        "state": "open",
        "boot_started_at": datetime(2026, 12, 17, 18, 0, 0, tzinfo=UTC),
        "created_at": datetime(2026, 12, 17, 18, 0, 0, tzinfo=UTC),
        "sandbox_vcpu": 2,
        "sandbox_ram_gib": 4,
    }
    defaults.update(overrides)
    return SimpleNamespace(**defaults)


def test_emit_interrupted_usage_schedules_gateway_settlement_for_metered_session(
    monkeypatch,
):
    session = _make_session()
    scheduled: list[tuple] = []

    monkeypatch.setattr(rl_sessions.transaction, "on_commit", lambda fn: fn())
    monkeypatch.setattr(
        rl_gateway_metering,
        "schedule_or_charge_now",
        lambda sid, hint, **kw: scheduled.append((sid, hint, kw)),
    )

    rl_sessions.emit_interrupted_usage(session)

    assert len(scheduled) == 1
    sid, hint, kw = scheduled[0]
    assert sid == session.id
    assert hint is None
    assert kw == {"billable": True, "server_move_count": 1}


def test_close_session_settles_unfinished_metered_session(monkeypatch):
    session = _make_session(grading={}, moves=[])
    scheduled: list[tuple] = []
    revoked: list = []

    monkeypatch.setattr(
        rl_sessions.RlSession,
        "no_workspace_objects",
        SimpleNamespace(
            filter=lambda **_kw: SimpleNamespace(update=lambda **_u: 1),
        ),
    )
    monkeypatch.setattr(
        "simulate.services.sandbox_ephemeral_key.revoke_ephemeral_sandbox_key",
        lambda _name: None,
    )
    monkeypatch.setattr(rl_sessions, "_revoke_metering_key", revoked.append)
    monkeypatch.setattr(rl_sessions.transaction, "on_commit", lambda fn: fn())
    monkeypatch.setattr(
        rl_gateway_metering,
        "schedule_or_charge_now",
        lambda sid, hint, **kw: scheduled.append((sid, hint, kw)),
    )

    rl_sessions.close_session(session)

    assert revoked == [session.id]
    assert len(scheduled) == 1
    assert scheduled[0][0] == session.id
    assert scheduled[0][2] == {"billable": False, "server_move_count": 0}


def test_delete_sandbox_settles_unfinished_metered_session_on_delete_and_early_return(
    monkeypatch,
):
    session = _make_session(provider_ref="sbx-del-1")
    scheduled: list[tuple] = []
    provider = MagicMock()
    provider.get.return_value = SimpleNamespace(id="sbx-del-1")
    provider.delete.return_value = True

    monkeypatch.setattr(
        rl_sessions.RlSession,
        "no_workspace_objects",
        SimpleNamespace(
            get=lambda **_kw: session,
            filter=lambda **_kw: SimpleNamespace(update=lambda **_u: 1),
        ),
    )
    monkeypatch.setattr(
        rl_sessions.hosted_sandbox, "get_sandbox_provider", lambda: provider
    )
    monkeypatch.setattr(
        rl_sessions, "_emit_rl_sandbox_runtime_events", lambda *_a, **_kw: 0
    )
    monkeypatch.setattr(
        rl_sessions, "_revoke_rl_ephemeral_gateway_key", lambda _id: None
    )
    monkeypatch.setattr(rl_sessions, "_revoke_metering_key", lambda _id: None)
    monkeypatch.setattr(
        "simulate.services.sandbox_admission.release_slot_by_provider_ref",
        lambda *_a, **_kw: None,
    )
    monkeypatch.setattr(rl_sessions.transaction, "on_commit", lambda fn: fn())
    monkeypatch.setattr(
        rl_gateway_metering,
        "schedule_or_charge_now",
        lambda sid, hint, **kw: scheduled.append((sid, hint, kw)),
    )

    assert rl_sessions._delete_sandbox(session.id, fetch_log=False) is True
    assert len(scheduled) == 1
    assert scheduled[0][0] == session.id

    # Early-return path (no provider_ref) also settles an unfinished metered session.
    no_ref_session = _make_session(provider_ref="")
    monkeypatch.setattr(
        rl_sessions.RlSession,
        "no_workspace_objects",
        SimpleNamespace(get=lambda **_kw: no_ref_session),
    )
    assert rl_sessions._delete_sandbox(no_ref_session.id, fetch_log=False) is True
    assert len(scheduled) == 2
    assert scheduled[1][0] == no_ref_session.id


def test_sweep_sessions_settles_unfinished_metered_sessions_without_pending_sandbox(
    monkeypatch,
):
    orphan = _make_session(provider_ref="", state="expired")
    settled_ids: list = []

    class _FakeQS:
        def __init__(self, items):
            self._items = items

        def exclude(self, **_kw):
            return self

        def order_by(self, *_args):
            return self

        def values_list(self, *_args, **_kw):
            return []

        def __getitem__(self, _slc):
            return self._items

    def fake_filter(*_args, **kwargs):
        if kwargs.get("metering_settled_at__isnull") is True:
            return _FakeQS([orphan])
        return _FakeQS([])

    monkeypatch.setattr(rl_sessions, "_end_lapsed", lambda _now: (0, 1))
    monkeypatch.setattr(rl_sessions, "cancel_sessions", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        rl_gateway_metering,
        "revoke_ended_session_keys",
        lambda _states: (1, 0),
    )
    monkeypatch.setattr(
        rl_sessions.RlSession,
        "no_workspace_objects",
        SimpleNamespace(filter=fake_filter),
    )
    monkeypatch.setattr(
        rl_sessions,
        "emit_interrupted_usage",
        lambda s: settled_ids.append(s.id),
    )

    counts = rl_sessions.sweep_sessions()
    assert counts["expired"] == 1
    assert settled_ids == [orphan.id]


def test_emit_interrupted_usage_is_idempotent_when_already_settled_or_finished(
    monkeypatch,
):
    scheduled: list = []
    monkeypatch.setattr(rl_sessions.transaction, "on_commit", lambda fn: fn())
    monkeypatch.setattr(
        rl_gateway_metering,
        "schedule_or_charge_now",
        lambda *a, **kw: scheduled.append((a, kw)),
    )

    # Already settled -> skipped.
    already_settled = _make_session(
        metering_settled_at=datetime(2026, 12, 17, 18, 5, 0, tzinfo=UTC)
    )
    rl_sessions.emit_interrupted_usage(already_settled)

    # Already finished normally -> skipped.
    already_finished = _make_session(
        finished_at=datetime(2026, 12, 17, 18, 5, 0, tzinfo=UTC)
    )
    rl_sessions.emit_interrupted_usage(already_finished)

    # Test evaluation session -> skipped.
    test_eval = _make_session(test_evaluation_id=uuid4())
    rl_sessions.emit_interrupted_usage(test_eval)

    assert scheduled == []


def test_bind_session_metering_key_fails_closed_when_platform_log_storage_is_off(
    monkeypatch,
):
    session = _make_session(metering_gateway_key_id="")
    platform_org = SimpleNamespace(id=uuid4())
    base_env = {"AGENTCC_API_KEY": "shared-fallback-key"}
    mint_calls: list = []

    monkeypatch.setattr(rl_gateway_metering, "platform_org", lambda: platform_org)
    monkeypatch.setattr(
        rl_gateway_metering,
        "bind_session_key",
        lambda s, env: (
            mint_calls.append((s, env)) or {**env, "AGENTCC_API_KEY": "minted"}
        ),
    )

    # Mode 'off' -> fails closed without minting a metering key.
    with patch(
        "agentcc.services.log_ingestion._gateway_log_storage_mode", return_value="off"
    ):
        result = rl_sessions._bind_session_metering_key(session, base_env)
    assert result == base_env
    assert mint_calls == []

    # Lookup error -> fails closed without minting a metering key.
    with patch(
        "agentcc.services.log_ingestion._gateway_log_storage_mode",
        side_effect=RuntimeError("db lookup failed"),
    ):
        result_err = rl_sessions._bind_session_metering_key(session, base_env)
    assert result_err == base_env
    assert mint_calls == []

    # Mode 'raw_050' -> enabled, proceeds to bind_session_key.
    with patch(
        "agentcc.services.log_ingestion._gateway_log_storage_mode",
        return_value="raw_050",
    ):
        result_ok = rl_sessions._bind_session_metering_key(session, base_env)
    assert result_ok["AGENTCC_API_KEY"] == "minted"
    assert len(mint_calls) == 1

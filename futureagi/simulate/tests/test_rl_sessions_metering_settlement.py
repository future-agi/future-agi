"""Tests for RL session interrupted metering settlement and sweep backstop."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock
from uuid import uuid4

import pytest
from django.utils import timezone

from simulate.models import RlSession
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

        def exclude(self, *_args, **_kw):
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

    assert scheduled == []

    # Test evaluation sessions invoked directly (e.g. rl_test_trials _Wait/_Stop)
    # are NOT silenced by emit_interrupted_usage itself.
    test_eval = _make_session(test_evaluation_id=uuid4())
    rl_sessions.emit_interrupted_usage(test_eval)
    assert len(scheduled) == 1
    assert scheduled[0][0][0] == test_eval.id


@pytest.mark.django_db
def test_sweep_sessions_not_starved_by_hundred_plus_waived_platform_failures(
    monkeypatch,
):
    """Over 100 waived platform-failure metered sessions (FAILED state, platform
    cancel_reason, or failure.code) must never starve a newer closed metered
    session from being scheduled by the oldest-first sweep backstop."""
    from accounts.models import Organization

    org = Organization.objects.create(name="RL Sweep Starvation Test Org")
    base_time = timezone.now() - timedelta(hours=4)

    waived_rows = []
    for i in range(105):
        ended_at = base_time + timedelta(seconds=i)
        if i < 60:
            state = RlSession.State.FAILED
            cancel_reason = ""
            failure = None
        elif i < 80:
            state = RlSession.State.CLOSED
            cancel_reason = "boot_failed"
            failure = None
        elif i < 95:
            state = RlSession.State.EXPIRED
            cancel_reason = "sandbox_lost"
            failure = None
        else:
            state = RlSession.State.CLOSED
            cancel_reason = ""
            failure = {"code": "sandbox_lost", "message": "lost"}
        waived_rows.append(
            RlSession(
                organization=org,
                state=state,
                provider_ref="",
                sandbox_token="tok",
                last_seen_at=ended_at,
                expires_at=ended_at + timedelta(minutes=10),
                ended_at=ended_at,
                sandbox_deleted_at=ended_at,
                finished_at=None,
                metering_gateway_key_id=f"gk-waived-{i:03d}",
                metering_settled_at=None,
                cancel_reason=cancel_reason,
                failure=failure,
            )
        )
    RlSession.no_workspace_objects.bulk_create(waived_rows)

    newer_closed = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.CLOSED,
        provider_ref="",
        sandbox_token="tok",
        last_seen_at=base_time + timedelta(hours=1),
        expires_at=base_time + timedelta(hours=2),
        ended_at=base_time + timedelta(hours=1),
        sandbox_deleted_at=base_time + timedelta(hours=1),
        finished_at=None,
        metering_gateway_key_id="gk-billable-newer",
        metering_settled_at=None,
        cancel_reason="",
        failure=None,
    )

    scheduled: list = []
    monkeypatch.setattr(rl_sessions, "_end_lapsed", lambda _now: (0, 0))
    monkeypatch.setattr(rl_sessions, "cancel_sessions", lambda *_a, **_kw: 0)
    monkeypatch.setattr(
        rl_gateway_metering,
        "revoke_ended_session_keys",
        lambda _states: (0, 0),
    )
    monkeypatch.setattr(rl_sessions.transaction, "on_commit", lambda fn: fn())
    monkeypatch.setattr(
        rl_gateway_metering,
        "schedule_or_charge_now",
        lambda sid, hint, **kw: scheduled.append((sid, hint, kw)),
    )

    rl_sessions.sweep_sessions()

    assert [sid for sid, _, _ in scheduled] == [newer_closed.id]


@pytest.mark.django_db
def test_forget_sandbox_for_retry_does_not_settle_starting_metered_session(
    monkeypatch,
):
    """Boot retries on a STARTING keyed session must not schedule settlement on
    either the empty-provider_ref early-return path or the post-delete path,
    while non-STARTING interrupted/failed sessions still emit."""
    from accounts.models import Organization

    org = Organization.objects.create(name="RL Boot Retry Metering Test Org")
    now = timezone.now()

    starting_no_ref = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.STARTING,
        provider_ref="",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=10),
        finished_at=None,
        metering_gateway_key_id="gk-retry-no-ref",
        metering_settled_at=None,
    )
    starting_with_ref = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.STARTING,
        provider_ref="sbx-retry-1",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=10),
        finished_at=None,
        metering_gateway_key_id="gk-retry-with-ref",
        metering_settled_at=None,
    )
    closed_with_ref = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.CLOSED,
        provider_ref="sbx-closed-1",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=10),
        ended_at=now,
        finished_at=None,
        metering_gateway_key_id="gk-closed-with-ref",
        metering_settled_at=None,
    )
    closed_no_ref = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.CLOSED,
        provider_ref="",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=10),
        ended_at=now,
        finished_at=None,
        metering_gateway_key_id="gk-closed-no-ref",
        metering_settled_at=None,
    )
    failed_session = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.FAILED,
        provider_ref="sbx-failed-1",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=10),
        ended_at=now,
        finished_at=None,
        failure={"code": "sandbox_start_failed", "message": "boot failed"},
        metering_gateway_key_id="gk-failed-1",
        metering_settled_at=None,
    )
    open_session = RlSession.no_workspace_objects.create(
        organization=org,
        state=RlSession.State.OPEN,
        provider_ref="sbx-open-1",
        sandbox_token="tok",
        last_seen_at=now,
        expires_at=now + timedelta(minutes=10),
        finished_at=None,
        metering_gateway_key_id="gk-open-1",
        metering_settled_at=None,
    )

    provider = MagicMock()
    provider.get.side_effect = lambda ref, **_kw: SimpleNamespace(id=ref)
    provider.delete.return_value = True

    scheduled: list[tuple] = []
    emitted_ids: list = []
    real_emit = rl_sessions.emit_interrupted_usage

    def _spy_emit(session):
        emitted_ids.append(session.id)
        return real_emit(session)

    monkeypatch.setattr(rl_sessions, "emit_interrupted_usage", _spy_emit)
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

    # 1. _forget_sandbox_for_retry on STARTING keyed session with empty provider_ref.
    assert rl_sessions._forget_sandbox_for_retry(starting_no_ref.id) is True
    assert emitted_ids == []
    assert scheduled == []

    # 2. _forget_sandbox_for_retry on STARTING keyed session with a sandbox ref.
    assert rl_sessions._forget_sandbox_for_retry(starting_with_ref.id) is True
    starting_with_ref.refresh_from_db()
    assert starting_with_ref.provider_ref == ""
    assert starting_with_ref.sandbox_deleted_at is None
    assert emitted_ids == []
    assert scheduled == []

    # 3. Direct _delete_sandbox on STARTING keyed sessions (both branches) also
    #    skips emit while the DB row is STARTING.
    assert rl_sessions._delete_sandbox(starting_no_ref.id, fetch_log=False) is True
    RlSession.no_workspace_objects.filter(id=starting_with_ref.id).update(
        provider_ref="sbx-retry-2"
    )
    assert rl_sessions._delete_sandbox(starting_with_ref.id, fetch_log=False) is True
    assert emitted_ids == []
    assert scheduled == []

    # 4. Non-STARTING interrupted/failed sessions still emit (CLOSED settles;
    #    FAILED reaches emit_interrupted_usage and is waived as platform failure).
    assert rl_sessions._delete_sandbox(closed_with_ref.id, fetch_log=False) is True
    assert rl_sessions._delete_sandbox(closed_no_ref.id, fetch_log=False) is True
    assert rl_sessions._delete_sandbox(failed_session.id, fetch_log=False) is True
    assert emitted_ids == [closed_with_ref.id, closed_no_ref.id, failed_session.id]
    assert [sid for sid, _, _ in scheduled] == [closed_with_ref.id, closed_no_ref.id]

    # 5. Direct emit_interrupted_usage on an OPEN session (play_trial path) still
    #    schedules settlement (no terminal-state guard in emit_interrupted_usage).
    rl_sessions.emit_interrupted_usage(open_session)
    assert [sid for sid, _, _ in scheduled] == [
        closed_with_ref.id,
        closed_no_ref.id,
        open_session.id,
    ]

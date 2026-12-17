"""A hosted job that stopped polling must not hold the queue.

A WAITING hosted row is kept (its place is for a resumed workflow), but while its
heartbeat is older than WAIT_STALENESS_SECONDS it is left out of admission ranking,
of the yield other sandbox kinds make to waiting hosted jobs, and of the wait
alerts. It stays in the queue summaries so positions do not go blank in an outage,
and it raises one alert of its own per time it goes stale.
"""

from __future__ import annotations

import uuid
from datetime import timedelta
from unittest.mock import patch

import pytest
from django.core.cache import cache
from django.utils import timezone
from structlog.testing import capture_logs

from accounts.models import Organization
from simulate.models import SandboxSlot
from simulate.services import sandbox_admission, sandbox_alerts
from simulate.services.hosted_harness import create_hosted_job
from simulate.tests.hosted_job_payloads import hosted_job_payload

SLACK = "simulate.services.sandbox_alerts.send_critical_slack_notification"
DESIGN = "simulate.tasks.harness_agent_versions.schedule_design_reading"


@pytest.fixture(autouse=True)
def _reset_caches():
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()
    yield
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()


def _org(name="liveness-org"):
    return Organization.objects.create(name=name)


def _job(org):
    job, _ = create_hosted_job(
        org, hosted_job_payload(), idempotency_key=f"test-{uuid.uuid4()}"
    )
    return job


def _row(job, state=SandboxSlot.State.WAITING):
    return SandboxSlot.no_workspace_objects.get(
        kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(job.id), state=state
    )


def _settings(settings, limit=1):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = limit
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 50
    settings.HOSTED_SANDBOX_MAX_WAIT_SECONDS = 300
    settings.HOSTED_SANDBOX_ALERT_QUEUE_LENGTH = 1000
    settings.HOSTED_SANDBOX_ALERT_OLDEST_WAIT_SECONDS = 100000


def _queue(org, count, *, age_minutes=30):
    """One blocker holds the only slot; `count` jobs wait, oldest first."""
    blocker = _job(org)
    held = sandbox_admission.try_acquire_hosted_job_slot(str(blocker.id))
    assert held.admitted
    base = timezone.now() - timedelta(minutes=age_minutes)
    waiters = []
    for idx in range(count):
        job = _job(org)
        decision = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
        assert not decision.admitted
        SandboxSlot.no_workspace_objects.filter(id=_row(job).id).update(
            enqueued_at=base + timedelta(seconds=idx)
        )
        waiters.append(job)
    return held.slot_id, waiters


def _go_stale(job, minutes=60):
    SandboxSlot.no_workspace_objects.filter(id=_row(job).id).update(
        wait_heartbeat_at=timezone.now() - timedelta(minutes=minutes)
    )


def _free_the_slot(slot_id):
    sandbox_admission.release_slot(slot_id, reason="done")


@pytest.mark.django_db
def test_a_stale_head_waiter_does_not_hold_the_free_slot(settings):
    _settings(settings)
    held, (oldest, newer) = _queue(_org(), 2)
    _go_stale(oldest)
    _free_the_slot(held)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(newer.id)).admitted


@pytest.mark.django_db
def test_a_live_head_waiter_still_goes_first(settings):
    _settings(settings)
    held, (oldest, newer) = _queue(_org(), 2)
    _free_the_slot(held)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(newer.id)).admitted
    assert sandbox_admission.try_acquire_hosted_job_slot(str(oldest.id)).admitted


@pytest.mark.django_db
def test_a_waiter_with_no_heartbeat_is_judged_by_when_it_queued(settings):
    _settings(settings)
    held, (oldest, newer) = _queue(_org(), 2)
    SandboxSlot.no_workspace_objects.filter(id=_row(oldest).id).update(
        wait_heartbeat_at=None, enqueued_at=timezone.now() - timedelta(hours=2)
    )
    _free_the_slot(held)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(newer.id)).admitted


@pytest.mark.django_db
def test_a_stale_row_is_kept_and_gets_its_place_back_when_it_polls(settings):
    _settings(settings)
    held, (oldest, newer) = _queue(_org(), 2)
    _go_stale(oldest)
    original = _row(oldest).enqueued_at
    # The workflow comes back and polls while the slot is still taken.
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(oldest.id)).admitted
    row = _row(oldest)
    assert row.enqueued_at == original
    assert row.wait_heartbeat_at > timezone.now() - timedelta(seconds=30)
    _free_the_slot(held)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(newer.id)).admitted
    assert sandbox_admission.try_acquire_hosted_job_slot(str(oldest.id)).admitted


@pytest.mark.django_db
def test_the_polling_jobs_own_stale_row_keeps_its_place_at_ranking(settings):
    _settings(settings)
    held, (oldest, newer) = _queue(_org(), 2)
    _go_stale(oldest)
    _free_the_slot(held)
    # Its own row looks dead when the decision is made, and it still goes first.
    decision = sandbox_admission.try_acquire_hosted_job_slot(str(oldest.id))
    assert decision.admitted
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(newer.id)).admitted


@pytest.mark.django_db
def test_queue_summaries_still_count_a_stale_row(settings):
    _settings(settings)
    _held, (oldest, newer) = _queue(_org(), 2)
    _go_stale(oldest)
    summaries = sandbox_admission.batch_capacity_queue_summaries([oldest.id, newer.id])
    assert set(summaries) == {str(oldest.id), str(newer.id)}
    assert summaries[str(oldest.id)]["position"] == 1
    assert summaries[str(newer.id)]["position"] == 2


@pytest.mark.django_db
def test_other_kinds_do_not_yield_to_a_stale_older_hosted_waiter(settings):
    _settings(settings, limit=2)
    org = _org()
    held = sandbox_admission.try_acquire_hosted_job_slot(str(_job(org).id))
    assert held.admitted
    # Fill the second slot so one hosted job has to wait.
    other = sandbox_admission.try_acquire_hosted_job_slot(str(_job(org).id))
    assert other.admitted
    waiter = _job(org)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(waiter.id)).admitted
    SandboxSlot.no_workspace_objects.filter(id=_row(waiter).id).update(
        enqueued_at=timezone.now() - timedelta(hours=2)
    )
    sandbox_admission.release_slot(other.slot_id, reason="done")
    kwargs = {
        "organization_id": org.id,
        "caller_enqueued_at": timezone.now() - timedelta(minutes=5),
    }
    # A live older hosted waiter is owed the free slot...
    assert (
        sandbox_admission.acquire_platform_slot(
            SandboxSlot.Kind.CHAT, "chat-live", **kwargs
        )
        is None
    )
    # ...a stale one is not.
    _go_stale(waiter)
    slot = sandbox_admission.acquire_platform_slot(
        SandboxSlot.Kind.CHAT, "chat-stale", **kwargs
    )
    assert slot is not None


@pytest.mark.django_db
def test_a_stale_waiter_alerts_once_and_stays_in_the_queue(settings):
    _settings(settings)
    _held, (waiter,) = _queue(_org(), 1)
    _go_stale(waiter)
    messages: list[str] = []
    with (
        patch(SLACK, side_effect=lambda msg, **_kw: messages.append(msg) or True),
        patch(DESIGN),
    ):
        first = sandbox_admission.reconcile_sandbox_slots()
        cache.clear()
        second = sandbox_admission.reconcile_sandbox_slots()
    assert first["alerts_stale_waiting"] == 1
    assert second["alerts_stale_waiting"] == 0
    assert len(messages) == 1
    assert str(waiter.id) in messages[0]
    assert _row(waiter).state == SandboxSlot.State.WAITING


@pytest.mark.django_db
def test_a_row_that_goes_stale_a_second_time_alerts_a_second_time(settings):
    _settings(settings)
    _held, (waiter,) = _queue(_org(), 1)
    messages: list[str] = []
    with (
        patch(SLACK, side_effect=lambda msg, **_kw: messages.append(msg) or True),
        patch(DESIGN),
    ):
        _go_stale(waiter)
        assert sandbox_admission.reconcile_sandbox_slots()["alerts_stale_waiting"] == 1
        assert sandbox_admission.reconcile_sandbox_slots()["alerts_stale_waiting"] == 0
        # The workflow polls again: the heartbeat returns and the row is live.
        assert not sandbox_admission.try_acquire_hosted_job_slot(
            str(waiter.id)
        ).admitted
        assert sandbox_admission.reconcile_sandbox_slots()["alerts_stale_waiting"] == 0
        _go_stale(waiter, minutes=45)
        assert sandbox_admission.reconcile_sandbox_slots()["alerts_stale_waiting"] == 1
        assert sandbox_admission.reconcile_sandbox_slots()["alerts_stale_waiting"] == 0
    assert len([m for m in messages if "stopped polling" in m]) == 2


@pytest.mark.django_db
def test_a_live_row_never_raises_the_stale_alert(settings):
    _settings(settings)
    _queue(_org(), 3, age_minutes=2)
    with patch(SLACK) as slack, patch(DESIGN):
        stats = sandbox_admission.reconcile_sandbox_slots()
    assert stats["alerts_stale_waiting"] == 0
    slack.assert_not_called()


@pytest.mark.django_db
def test_fifty_stale_rows_send_one_message_and_one_log_line(settings):
    _settings(settings)
    _held, waiters = _queue(_org(), 50)
    SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB, state=SandboxSlot.State.WAITING
    ).update(wait_heartbeat_at=timezone.now() - timedelta(minutes=20))
    messages: list[str] = []
    with (
        capture_logs() as logs,
        patch(SLACK, side_effect=lambda msg, **_kw: messages.append(msg) or True),
        patch(DESIGN),
    ):
        stats = sandbox_admission.reconcile_sandbox_slots()
    assert stats["alerts_stale_waiting"] == 50
    stale_messages = [m for m in messages if "stopped polling" in m]
    assert len(stale_messages) == 1
    assert "50" in stale_messages[0]
    skipped = [e for e in logs if e["event"] == "sandbox_stale_waiting_hosted_skipped"]
    assert len(skipped) == 1
    assert skipped[0]["count"] == 50
    assert len(skipped[0]["sample_job_ids"]) <= 5
    assert {str(w.id) for w in waiters} >= set(skipped[0]["sample_job_ids"])


@pytest.mark.django_db
def test_a_stale_row_is_not_input_to_the_max_wait_or_queue_alerts(settings):
    _settings(settings)
    settings.HOSTED_SANDBOX_ALERT_QUEUE_LENGTH = 1
    _held, (waiter,) = _queue(_org(), 1)
    _go_stale(waiter)
    with patch(SLACK, return_value=True) as slack, patch(DESIGN):
        stats = sandbox_admission.reconcile_sandbox_slots()
    assert stats["alerts_max_wait"] == 0
    assert stats["alerts_queue_length"] == 0
    assert stats["alerts_oldest_wait"] == 0
    assert _row(waiter).max_wait_alerted_at is None
    assert slack.call_count == 1  # the stale-waiter message only


@pytest.mark.django_db
def test_after_a_stall_every_job_is_admitted_in_its_original_order(settings):
    _settings(settings)
    held, waiters = _queue(_org(), 6)
    SandboxSlot.no_workspace_objects.filter(
        kind=SandboxSlot.Kind.HOSTED_JOB, state=SandboxSlot.State.WAITING
    ).update(wait_heartbeat_at=timezone.now() - timedelta(minutes=20))
    with patch(DESIGN):
        sandbox_admission.reconcile_sandbox_slots()
    # The poll workers return: every job polls once, newest first, while the slot
    # is taken. Nothing is admitted and every row is live again.
    for job in reversed(waiters):
        assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    _free_the_slot(held)
    remaining = list(waiters)
    admitted: list[str] = []
    while remaining:
        for job in reversed(remaining):
            decision = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
            if decision.admitted:
                admitted.append(str(job.id))
                remaining.remove(job)
                sandbox_admission.release_slot(decision.slot_id, reason="done")
                break
        else:
            pytest.fail(f"the queue stalled with {len(remaining)} jobs left")
    assert admitted == [str(w.id) for w in waiters]


@pytest.mark.django_db
def test_every_waiting_state_check_shares_one_staleness_rule():
    now = timezone.now()
    cutoff = now - timedelta(seconds=sandbox_admission.WAIT_STALENESS_SECONDS)
    row = SandboxSlot(
        kind=SandboxSlot.Kind.HOSTED_JOB,
        state=SandboxSlot.State.WAITING,
        enqueued_at=now - timedelta(hours=1),
        wait_heartbeat_at=cutoff,
    )
    # Exactly at the cutoff counts as live, as has_fresh_waiting_slot decides it.
    assert sandbox_admission._waiter_is_live(row, now) is True
    row.wait_heartbeat_at = cutoff - timedelta(seconds=1)
    assert sandbox_admission._waiter_is_live(row, now) is False
    row.wait_heartbeat_at = None
    assert sandbox_admission._waiter_is_live(row, now) is False
    row.enqueued_at = cutoff
    assert sandbox_admission._waiter_is_live(row, now) is True


@pytest.mark.django_db
def test_the_org_limit_prefetch_reads_only_live_waiters(settings):
    _settings(settings)
    org_live, org_stale = _org("live-org"), _org("stale-org")
    held, (live,) = _queue(org_live, 1)
    stale_job = _job(org_stale)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(stale_job.id)).admitted
    _go_stale(stale_job)
    seen: list[list] = []
    with patch(
        "simulate.services.sandbox_admission.pre_resolve_org_limits",
        side_effect=lambda ids, **_kw: seen.append(list(ids)) or {},
    ):
        sandbox_admission.pre_resolve_waiting_org_limits()
    assert seen == [[org_live.id]]
    assert held and live


@pytest.mark.django_db
def test_two_passes_that_read_the_same_stale_row_alert_once(settings):
    _settings(settings)
    _held, (waiter,) = _queue(_org(), 1)
    _go_stale(waiter)
    # Two reconcilers read the row before either has claimed it.
    snapshot_a = [_row(waiter)]
    snapshot_b = [_row(waiter)]
    with patch(SLACK, return_value=True) as slack:
        now = timezone.now()
        first = sandbox_alerts.evaluate_stale_waiter_alerts(
            snapshot_a, now=now, stale_after_seconds=300
        )
        second = sandbox_alerts.evaluate_stale_waiter_alerts(
            snapshot_b, now=now, stale_after_seconds=300
        )
    assert first["alerts_stale_waiting"] == 1
    assert second["alerts_stale_waiting"] == 0
    assert slack.call_count == 1


@pytest.mark.django_db
def test_the_sql_form_of_the_staleness_rule_agrees_with_the_python_form(settings):
    _settings(settings)
    now = timezone.now()
    cutoff = now - timedelta(seconds=sandbox_admission.WAIT_STALENESS_SECONDS)
    org = _org("sql-rule")
    cases = {
        "heartbeat at the cutoff": {"wait_heartbeat_at": cutoff},
        "heartbeat a second older": {
            "wait_heartbeat_at": cutoff - timedelta(seconds=1)
        },
        "no heartbeat, queued at the cutoff": {"enqueued_at": cutoff},
        "no heartbeat, queued a second earlier": {
            "enqueued_at": cutoff - timedelta(seconds=1)
        },
        "old heartbeat but a retry time still ahead": {
            "wait_heartbeat_at": cutoff - timedelta(minutes=30),
            "retry_after_at": now + timedelta(minutes=5),
        },
        "old heartbeat and a retry time already past": {
            "wait_heartbeat_at": cutoff - timedelta(minutes=30),
            "retry_after_at": now - timedelta(minutes=1),
        },
    }
    rows = {}
    for label, fields in cases.items():
        defaults = {"enqueued_at": now - timedelta(hours=1), "wait_heartbeat_at": None}
        defaults.update(fields)
        rows[label] = SandboxSlot.no_workspace_objects.create(
            organization_id=org.id,
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(uuid.uuid4()),
            state=SandboxSlot.State.WAITING,
            **defaults,
        )
    live_in_sql = set(
        SandboxSlot.no_workspace_objects.filter(
            sandbox_admission._fresh_waiting_q(now),
            id__in=[r.id for r in rows.values()],
        ).values_list("id", flat=True)
    )
    for label, row in rows.items():
        assert (row.id in live_in_sql) == sandbox_admission._waiter_is_live(row, now), (
            label
        )
    assert live_in_sql == {
        rows["heartbeat at the cutoff"].id,
        rows["no heartbeat, queued at the cutoff"].id,
        rows["old heartbeat but a retry time still ahead"].id,
    }


@pytest.mark.django_db
def test_a_rate_limited_waiter_backing_off_for_a_long_time_is_not_stale(settings):
    _settings(settings)
    held, (waiter, newer) = _queue(_org(), 2)
    # The provider asked it to come back in 15 minutes: its poll gap is that long.
    SandboxSlot.no_workspace_objects.filter(id=_row(waiter).id).update(
        wait_heartbeat_at=timezone.now() - timedelta(minutes=10),
        retry_after_at=timezone.now() + timedelta(minutes=5),
    )
    messages: list[str] = []
    with (
        patch(SLACK, side_effect=lambda msg, **_kw: messages.append(msg) or True),
        patch(DESIGN),
    ):
        stats = sandbox_admission.reconcile_sandbox_slots()
    assert stats["alerts_stale_waiting"] == 0
    assert not [m for m in messages if "stopped polling" in m]
    # It is still ahead of the newer waiter: it keeps its place in the ranking.
    _free_the_slot(held)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(newer.id)).admitted


@pytest.mark.django_db
def test_a_waiter_whose_backoff_has_passed_goes_stale_like_any_other(settings):
    _settings(settings)
    _held, (waiter,) = _queue(_org(), 1)
    SandboxSlot.no_workspace_objects.filter(id=_row(waiter).id).update(
        wait_heartbeat_at=timezone.now() - timedelta(minutes=30),
        retry_after_at=timezone.now() - timedelta(minutes=10),
    )
    with patch(SLACK, return_value=True), patch(DESIGN):
        stats = sandbox_admission.reconcile_sandbox_slots()
    assert stats["alerts_stale_waiting"] == 1

"""A hosted job admitted but never launched keeps its place when its lease lapses.

The launch queue can lag past the 75 s lease. The slot is then released as
lease_expired, and the next poll found no pending row and queued the job as new:
behind every job that had been waiting behind it. The next row carries the old
enqueued_at (and the max-wait alert stamp) when, and only when, the job's newest
released row is a lease_expired row that never held a sandbox.
"""

from __future__ import annotations

import uuid
from datetime import timedelta

import pytest
from django.utils import timezone

from accounts.models import Organization
from simulate.constants.hosted_harness import USER_CANCELED
from simulate.models import HostedHarnessJob, SandboxSlot
from simulate.services import sandbox_admission, sandbox_alerts
from simulate.services.hosted_harness import create_hosted_job, request_cancellation
from simulate.tests.hosted_job_payloads import hosted_job_payload

KIND = SandboxSlot.Kind.HOSTED_JOB


@pytest.fixture(autouse=True)
def _reset_caches():
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()
    yield
    sandbox_admission.clear_provider_cooldown()
    sandbox_alerts.clear_alert_dedupe_state()


@pytest.fixture
def org(settings):
    settings.HOSTED_SANDBOX_PROVIDER_CONCURRENT_LIMIT = 1
    settings.HOSTED_SANDBOX_PLATFORM_HEADROOM_PERCENT = 0
    settings.HOSTED_SANDBOX_MAX_JOBS_PER_ORG_DEFAULT = 50
    return Organization.objects.create(name="carry-org")


def _job(org):
    job, _ = create_hosted_job(
        org, hosted_job_payload(), idempotency_key=f"test-{uuid.uuid4()}"
    )
    return job


def _rows(job, **filters):
    return SandboxSlot.no_workspace_objects.filter(
        kind=KIND, owner_id=str(job.id), **filters
    )


def _admit(job, *, enqueued_at):
    decision = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert decision.admitted
    _rows(job, id=decision.slot_id).update(enqueued_at=enqueued_at)
    return decision.slot_id


def _lapse(slot_id):
    SandboxSlot.no_workspace_objects.filter(id=slot_id).update(
        lease_expires_at=timezone.now() - timedelta(seconds=5)
    )


def _history(job, reason, *, released_ago, enqueued_ago=60, provider_ref="", **extra):
    now = timezone.now()
    return SandboxSlot.no_workspace_objects.create(
        organization_id=job.organization_id,
        kind=KIND,
        owner_id=str(job.id),
        state=SandboxSlot.State.RELEASED,
        release_reason=reason,
        provider_ref=provider_ref,
        enqueued_at=now - timedelta(minutes=enqueued_ago),
        released_at=now - timedelta(minutes=released_ago),
        **extra,
    )


@pytest.mark.django_db
def test_a_lapsed_job_parked_behind_a_new_holder_keeps_its_place(org):
    t0 = timezone.now() - timedelta(minutes=20)
    job, taker, late = _job(org), _job(org), _job(org)
    slot = _admit(job, enqueued_at=t0)
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(taker.id)).admitted
    _lapse(slot)
    # The lapse frees the slot and the next job in line takes it.
    taken = sandbox_admission.try_acquire_hosted_job_slot(str(taker.id))
    assert taken.admitted
    assert _rows(job, id=slot).get().release_reason == "lease_expired"
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(late.id)).admitted
    _rows(late, state=SandboxSlot.State.WAITING).update(
        enqueued_at=timezone.now() - timedelta(minutes=5)
    )
    # The lapsed job polls: no free slot, so it is parked, with its old place.
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    assert _rows(job, state=SandboxSlot.State.WAITING).get().enqueued_at == t0
    sandbox_admission.release_slot(taken.slot_id, reason="done")
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(late.id)).admitted
    assert sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted


@pytest.mark.django_db
def test_a_free_slot_admits_a_lapsed_job_with_its_old_place(org):
    t0 = timezone.now() - timedelta(minutes=20)
    job, waiter = _job(org), _job(org)
    slot = _admit(job, enqueued_at=t0)
    # A job that queued after it is waiting for the same slot.
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(waiter.id)).admitted
    _rows(waiter, state=SandboxSlot.State.WAITING).update(
        enqueued_at=timezone.now() - timedelta(minutes=10)
    )
    _lapse(slot)
    # At ranking time the lapsed job's place is its old one, ahead of the waiter,
    # so it is admitted again and the waiter is not.
    decision = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert decision.admitted
    assert decision.slot_id != slot
    assert _rows(job, id=decision.slot_id).get().enqueued_at == t0


@pytest.mark.django_db
def test_a_lapse_with_no_poll_in_between_is_carried_however_old(org):
    job = _job(org)
    _history(job, "lease_expired", released_ago=300, enqueued_ago=400)
    old = _rows(job).get().enqueued_at
    assert sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    assert _rows(job, state=SandboxSlot.State.ACQUIRING).get().enqueued_at == old


@pytest.mark.django_db
def test_the_max_wait_alert_stamp_is_carried_too(org):
    job, blocker = _job(org), _job(org)
    stamp = timezone.now() - timedelta(minutes=5)
    _history(job, "lease_expired", released_ago=1, max_wait_alerted_at=stamp)
    _admit(blocker, enqueued_at=timezone.now() - timedelta(minutes=30))
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.WAITING).get()
    assert row.max_wait_alerted_at == stamp


@pytest.mark.django_db
def test_a_lapse_that_held_a_sandbox_is_not_carried(org):
    job = _job(org)
    _history(job, "lease_expired", released_ago=1, provider_ref="sbx-held")
    assert sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.ACQUIRING).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_another_jobs_lapse_is_not_carried(org):
    other, job = _job(org), _job(org)
    _history(other, "lease_expired", released_ago=1)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.ACQUIRING).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
@pytest.mark.parametrize("reason", ["done", "canceled", "retry_settled", "admitted"])
def test_a_row_released_for_another_reason_is_not_carried(org, reason):
    job = _job(org)
    _history(job, reason, released_ago=1)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.ACQUIRING).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_only_the_newest_released_row_counts(org):
    job = _job(org)
    _history(job, "lease_expired", released_ago=30, enqueued_ago=60)
    _history(job, "done", released_ago=2, enqueued_ago=3)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.ACQUIRING).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_a_newer_running_row_means_the_lapse_is_not_carried(org):
    job = _job(org)
    _history(job, "lease_expired", released_ago=10, enqueued_ago=60)
    SandboxSlot.no_workspace_objects.create(
        organization_id=job.organization_id,
        kind=KIND,
        owner_id=str(job.id),
        state=SandboxSlot.State.ACTIVE,
        provider_ref="sbx-running-later",
        enqueued_at=timezone.now() - timedelta(minutes=5),
        lease_expires_at=timezone.now() + timedelta(minutes=5),
    )
    # The running row holds the only slot, so the poll is parked as new.
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.WAITING).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_a_rate_limit_deferral_after_a_lapse_keeps_the_place(org):
    t0 = timezone.now() - timedelta(minutes=20)
    job = _job(org)
    slot = _admit(job, enqueued_at=t0)
    alerted = timezone.now() - timedelta(minutes=3)
    _rows(job, id=slot).update(max_wait_alerted_at=alerted)
    _lapse(slot)
    sandbox_admission._expire_stale_leases(timezone.now())
    assert _rows(job, id=slot).get().release_reason == "lease_expired"
    sandbox_admission.defer_slot_for_rate_limit(slot, job=job, retry_after_seconds=2.0)
    row = _rows(job, state=SandboxSlot.State.WAITING).get()
    assert row.enqueued_at == t0
    assert row.max_wait_alerted_at == alerted


@pytest.mark.django_db
def test_the_lookup_has_an_index_it_can_use():
    names = {index.name for index in SandboxSlot._meta.indexes}
    assert "idx_sbx_slot_rel_owner" in names
    index = next(
        i for i in SandboxSlot._meta.indexes if i.name == "idx_sbx_slot_rel_owner"
    )
    assert list(index.fields) == ["kind", "owner_id", "-released_at"]
    assert "released" in str(index.condition)


@pytest.mark.django_db
def test_a_lapse_that_was_canceled_and_retried_does_not_inherit_the_old_place(org):
    two_days_ago = timezone.now() - timedelta(days=2)
    job = _job(org)
    slot = _admit(job, enqueued_at=two_days_ago)
    _rows(job, id=slot).update(max_wait_alerted_at=two_days_ago)
    _lapse(slot)
    sandbox_admission._expire_stale_leases(timezone.now())
    assert _rows(job, id=slot).get().release_reason == "lease_expired"
    # The user cancels the job: the cancel releases whatever the job still holds.
    sandbox_admission.release_pending_slots(KIND, str(job.id), reason="canceled")
    # Later the same job is retried under the same id and asks for a slot.
    retried = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert retried.admitted
    row = _rows(job, id=retried.slot_id).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)
    assert row.max_wait_alerted_at is None


@pytest.mark.django_db
def test_a_lapse_before_a_retry_is_fenced_and_a_waiting_retry_starts_fresh(org):
    two_days_ago = timezone.now() - timedelta(days=2)
    job, other = _job(org), _job(org)
    slot = _admit(job, enqueued_at=two_days_ago)
    _lapse(slot)
    sandbox_admission._expire_stale_leases(timezone.now())
    # A retry puts the job back in the queue: it fences the lapse first.
    assert sandbox_admission.fence_lapsed_slots(KIND, str(job.id), reason="retry") == 1
    assert _rows(job, id=slot).get().release_reason == "retry"
    # Another job holds the slot, so the retried job waits, from now.
    assert sandbox_admission.try_acquire_hosted_job_slot(str(other.id)).admitted
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.WAITING).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)


@pytest.mark.django_db
def test_fencing_touches_only_the_lapsed_rows_of_that_job(org):
    job, other = _job(org), _job(org)
    lapsed = _history(job, "lease_expired", released_ago=10)
    finished = _history(job, "done", released_ago=20)
    others = _history(other, "lease_expired", released_ago=10)
    assert sandbox_admission.fence_lapsed_slots(KIND, str(job.id), reason="retry") == 1
    assert SandboxSlot.no_workspace_objects.get(id=lapsed.id).release_reason == "retry"
    assert SandboxSlot.no_workspace_objects.get(id=finished.id).release_reason == "done"
    assert (
        SandboxSlot.no_workspace_objects.get(id=others.id).release_reason
        == "lease_expired"
    )
    # Run twice: nothing left to fence.
    assert sandbox_admission.fence_lapsed_slots(KIND, str(job.id), reason="retry") == 0


@pytest.mark.django_db
def test_a_self_resuming_stale_waiter_keeps_its_retry_time(org):
    job = _job(org)
    held = sandbox_admission.try_acquire_hosted_job_slot(str(_job(org).id))
    assert held.admitted
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    later = timezone.now() + timedelta(minutes=10)
    _rows(job, state=SandboxSlot.State.WAITING).update(
        retry_after_at=later,
        wait_heartbeat_at=timezone.now() - timedelta(seconds=900),
    )
    sandbox_admission.release_slot(held.slot_id, reason="done")
    # The waiter's retry time is ahead, so it counts as alive (not stale) and
    # competes with that time: it is not admitted early, and keeps the time.
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.WAITING).get()
    assert row.retry_after_at == later


@pytest.mark.django_db
def test_a_lapse_then_a_failure_then_a_rerun_starts_from_now(org):
    two_days_ago = timezone.now() - timedelta(days=2)
    job, other = _job(org), _job(org)
    slot = _admit(job, enqueued_at=two_days_ago)
    _rows(job, id=slot).update(max_wait_alerted_at=two_days_ago)
    _lapse(slot)
    sandbox_admission._expire_stale_leases(timezone.now())
    # The job ends before it polls again, and is later put back in the queue for a
    # rerun under the same id: the rerun path fences what the old attempt left.
    sandbox_admission.fence_lapsed_hosted_job_slots(job.id)
    assert sandbox_admission.try_acquire_hosted_job_slot(str(other.id)).admitted
    assert not sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).admitted
    row = _rows(job, state=SandboxSlot.State.WAITING).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)
    assert row.max_wait_alerted_at is None


@pytest.mark.django_db
def test_the_index_exists_in_the_database_not_only_in_the_model():
    from django.db import connection

    with connection.cursor() as cursor:
        constraints = connection.introspection.get_constraints(
            cursor, SandboxSlot._meta.db_table
        )
    assert "idx_sbx_slot_rel_owner" in constraints


def _lapsed_and_old(org):
    """A job whose admission lease lapsed long ago, with an old alert stamp."""
    two_days_ago = timezone.now() - timedelta(days=2)
    job = _job(org)
    slot = _admit(job, enqueued_at=two_days_ago)
    _rows(job, id=slot).update(max_wait_alerted_at=two_days_ago)
    _lapse(slot)
    sandbox_admission._expire_stale_leases(timezone.now())
    assert _rows(job, id=slot).get().release_reason == "lease_expired"
    return job


def _cancel_flag(job, value):
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        cancel_requested_at=value
    )


def _assert_starts_fresh(job):
    assert sandbox_admission._carried_wait(str(job.id)) == (None, None)
    retried = sandbox_admission.try_acquire_hosted_job_slot(str(job.id))
    assert retried.admitted
    row = _rows(job, id=retried.slot_id).get()
    assert row.enqueued_at > timezone.now() - timedelta(minutes=1)
    assert row.max_wait_alerted_at is None


@pytest.mark.django_db
def test_a_cancel_seen_by_the_next_admission_poll_fences_the_lapse(org):
    job = _lapsed_and_old(org)
    # The job was canceled without any pending row to release: the workflow's
    # next admission poll is what notices.
    _cancel_flag(job, timezone.now())
    assert sandbox_admission.try_acquire_hosted_job_slot(str(job.id)).canceled
    # The same id is later retried.
    _cancel_flag(job, None)
    _assert_starts_fresh(job)


@pytest.mark.django_db
def test_a_cancel_seen_by_a_rate_limit_deferral_fences_the_lapse(org):
    job = _lapsed_and_old(org)
    _cancel_flag(job, timezone.now())
    sandbox_admission.defer_slot_for_rate_limit(None, job=job)
    # The deferral started a provider cooldown; the retry comes after it.
    sandbox_admission.clear_provider_cooldown()
    _cancel_flag(job, None)
    _assert_starts_fresh(job)


@pytest.mark.django_db
def test_a_cancel_of_a_job_waiting_for_capacity_fences_the_lapse(org):
    job = _lapsed_and_old(org)
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.WAITING_FOR_CAPACITY
    )
    job.refresh_from_db()
    request_cancellation(job, USER_CANCELED)
    assert (
        HostedHarnessJob.no_workspace_objects.get(id=job.id).state
        == HostedHarnessJob.State.CANCELED
    )
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        state=HostedHarnessJob.State.QUEUED, cancel_requested_at=None
    )
    _assert_starts_fresh(job)


@pytest.mark.django_db
def test_the_carry_lookup_reads_in_the_order_of_its_index(org):
    from django.db import connection
    from django.test.utils import CaptureQueriesContext

    job = _lapsed_and_old(org)
    with CaptureQueriesContext(connection) as queries:
        sandbox_admission._carried_wait(str(job.id))
    sql = next(q["sql"] for q in queries if "released_at" in q["sql"])
    assert '"released_at" IS NOT NULL' in sql
    assert "NULLS LAST" not in sql
    assert '"released_at" DESC' in sql

"""Tests for hosted harness job -> attempt lock ordering and cleanup queued-rerun protection."""

import uuid

import pytest
from django.db import connection
from django.utils import timezone

from accounts.models.organization import Organization
from accounts.models.workspace import Workspace
from simulate.models.hosted_harness import HostedHarnessAttempt, HostedHarnessJob
from simulate.services.hosted_harness import record_cleanup


def _create_job_and_attempt(*, job_state, current_attempt_number=1, attempt_number=1):
    suffix = uuid.uuid4().hex[:8]
    org = Organization.objects.create(name=f"hh-lock-org-{suffix}")
    ws = Workspace.no_workspace_objects.create(
        name=f"ws-{suffix}", organization=org, is_default=True, is_active=True
    )
    now = timezone.now()
    job = HostedHarnessJob.no_workspace_objects.create(
        run_id=uuid.uuid4(),
        idempotency_key=f"idem-{suffix}",
        request_digest=f"sha256:{suffix}",
        schema_version="v1",
        payload={},
        seed=0,
        scenario_count=1,
        artifact_level="summary",
        max_artifact_bytes=1024,
        deadline_at=now + timezone.timedelta(minutes=10),
        organization=org,
        workspace=ws,
        state=job_state,
        current_attempt_number=current_attempt_number,
    )
    attempt = HostedHarnessAttempt.no_workspace_objects.create(
        job=job,
        attempt_number=attempt_number,
        state=HostedHarnessAttempt.State.RUNNING,
        provider_ref=f"sbx-{suffix}",
        expires_at=timezone.now(),
    )
    return job, attempt


@pytest.mark.django_db
def test_record_cleanup_locks_job_before_attempt():
    job, attempt = _create_job_and_attempt(
        job_state=HostedHarnessJob.State.RUNNING,
        current_attempt_number=2,
        attempt_number=1,
    )
    job_table = HostedHarnessJob._meta.db_table
    attempt_table = HostedHarnessAttempt._meta.db_table
    for_update_tables = []

    def record_locks(execute, sql, params, many, context):
        upper = sql.upper()
        if "FOR UPDATE" in upper:
            if job_table in sql:
                for_update_tables.append("job")
            elif attempt_table in sql:
                for_update_tables.append("attempt")
        return execute(sql, params, many, context)

    with connection.execute_wrapper(record_locks):
        record_cleanup(
            attempt.id,
            provider_ref=attempt.provider_ref,
            verified_absent=True,
        )

    assert "job" in for_update_tables and "attempt" in for_update_tables
    assert for_update_tables.index("job") < for_update_tables.index("attempt"), (
        f"Expected job lock before attempt lock, observed: {for_update_tables}"
    )


@pytest.mark.django_db
def test_record_cleanup_preserves_queued_rerun_job_state():
    job, attempt = _create_job_and_attempt(
        job_state=HostedHarnessJob.State.QUEUED,
        current_attempt_number=1,
        attempt_number=1,
    )

    returned_job = record_cleanup(
        attempt.id,
        provider_ref=attempt.provider_ref,
        verified_absent=True,
    )

    job.refresh_from_db()
    assert returned_job.state == HostedHarnessJob.State.QUEUED
    assert job.state == HostedHarnessJob.State.QUEUED


@pytest.mark.django_db
@pytest.mark.parametrize("requeued", [False, True], ids=["current", "requeued"])
@pytest.mark.parametrize(
    "waiting",
    [HostedHarnessJob.State.WAITING_FOR_CAPACITY, HostedHarnessJob.State.ADMITTED],
)
def test_record_cleanup_ends_a_waiting_job_only_from_its_current_attempt(
    waiting, requeued
):
    job, attempt = _create_job_and_attempt(job_state=waiting)
    if requeued:
        HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
            credentials_revoked_through=attempt.attempt_number
        )

    record_cleanup(attempt.id, provider_ref=attempt.provider_ref, verified_absent=True)

    job.refresh_from_db()
    attempt.refresh_from_db()
    assert job.state == (waiting if requeued else HostedHarnessJob.State.FAILED)
    assert attempt.cleanup_verified_at is not None

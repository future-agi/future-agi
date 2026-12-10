from unittest.mock import patch

import pytest

from simulate.models import HostedHarnessJob
from simulate.services.harness_build_retry import retry_failed_build
from simulate.services.hosted_harness import register_attempt
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.tests.test_build_lifecycle_fixes import (
    AUTHORING,
    BASE_URL,
    START,
    _failed_build,
)


def _stopped_after_first_attempt(user, workspace):
    job = _failed_build(user, workspace, None)
    job.state = HostedHarnessJob.State.QUEUED
    job.save(update_fields=["state"])
    first = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
    assert first.attempt_number == 1
    job.refresh_from_db()
    job.state = HostedHarnessJob.State.FAILED
    job.current_stage = "failed"
    job.save(update_fields=["state", "current_stage"])
    return job


@pytest.mark.django_db
class TestRetryAttemptBudget:
    def test_a_retried_build_gets_the_retry_budget_of_a_new_build(
        self, user, workspace
    ):
        job = _stopped_after_first_attempt(user, workspace)
        assert job.payload["retry"]["max_infrastructure_attempts"] == 2

        with patch(AUTHORING), patch(START):
            retry_failed_build(job, user=user, base_url=BASE_URL)

        job.refresh_from_db()
        assert job.payload["metadata"]["attempt_cycle_start"] == 2
        second = register_attempt(job.id, endpoint_base_url=BASE_URL).attempt
        assert second.attempt_number == 2
        gateway = HostedHarnessGateway.__new__(HostedHarnessGateway)
        # A first transient failure of the retried build gets a fresh attempt.
        assert gateway._should_retry(second, "infrastructure")

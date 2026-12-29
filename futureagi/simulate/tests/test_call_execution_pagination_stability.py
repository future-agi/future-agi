"""Regression tests ensuring paginated call lists stay stable across eval-only reruns."""

from datetime import timedelta

import pytest
from django.utils import timezone

from simulate.models import Scenarios
from simulate.models.run_test import RunTest
from simulate.models.test_execution import CallExecution, TestExecution

pytestmark = pytest.mark.django_db


def test_interleaved_eval_rerun_does_not_omit_or_duplicate_paginated_calls(
    auth_client, user, workspace
):
    scenario = Scenarios.objects.create(
        name="Pagination stability scenario",
        organization=user.organization,
        workspace=workspace,
    )
    run_test = RunTest.objects.create(
        name="Pagination stability run",
        organization=user.organization,
        workspace=workspace,
    )
    execution = TestExecution.objects.create(
        run_test=run_test,
        status=TestExecution.ExecutionStatus.COMPLETED,
    )

    base_time = timezone.now() - timedelta(minutes=10)
    calls = []
    for idx in range(4):
        call = CallExecution.objects.create(
            test_execution=execution,
            scenario=scenario,
            status=CallExecution.CallStatus.COMPLETED,
        )
        ts = base_time + timedelta(seconds=idx * 10)
        CallExecution.objects.filter(pk=call.pk).update(created_at=ts, updated_at=ts)
        call.refresh_from_db()
        calls.append(call)

    # Newest-first creation order: calls[3], calls[2], calls[1], calls[0]
    page1 = auth_client.get(
        f"/simulate/test-executions/{execution.id}/",
        {"page": 1, "limit": 2},
    )
    assert page1.status_code == 200
    page1_ids = [row["id"] for row in page1.data["results"]]
    assert len(page1_ids) == 2

    # Simulate an eval-only rerun on call C (one of the page-2 calls), advancing updated_at
    call_c = next(c for c in calls if str(c.id) not in page1_ids)
    call_c.eval_outputs = {"eval_1": {"score": 1.0}}
    call_c.save()

    page2 = auth_client.get(
        f"/simulate/test-executions/{execution.id}/",
        {"page": 2, "limit": 2},
    )
    assert page2.status_code == 200
    page2_ids = [row["id"] for row in page2.data["results"]]
    assert len(page2_ids) == 2

    all_seen = page1_ids + page2_ids
    assert len(all_seen) == 4
    assert len(set(all_seen)) == 4
    assert set(all_seen) == {str(c.id) for c in calls}
    assert str(call_c.id) in page2_ids

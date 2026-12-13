from __future__ import annotations

from datetime import UTC, datetime
from uuid import uuid4

import pytest
from django.db import connection
from django.test.utils import CaptureQueriesContext

from simulate.models import (
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.models.hosted_harness import TaskSplit
from simulate.services import harness_usage, rl_runs
from simulate.services.hosted_harness import (
    canonical_digest,
    create_hosted_job,
    provision_scenarios,
    register_attempt,
)
from simulate.services.hosted_harness_ingestion import (
    ingest_event_batch,
    ingest_result_receipt,
)
from simulate.tests.test_hosted_harness_channels import _payload


def _setup_provisioned_job(organization, *, payload_override: dict | None = None):
    payload = _payload()
    if payload_override:
        payload.update(payload_override)
    job, _ = create_hosted_job(organization, payload, idempotency_key=str(uuid4()))
    capability = register_attempt(job.id, endpoint_base_url="https://platform.example")
    attempt = capability.attempt
    provision_scenarios(
        attempt,
        {
            "name": "Scaling suite",
            "modality": "text",
            "personas": [
                {
                    "scenario_key": "scenario-base",
                    "name": "Caller",
                    "situation": "Ask",
                    "outcome": "Answer",
                }
            ],
        },
    )
    job.refresh_from_db()
    test_execution = TestExecution.no_workspace_objects.create(
        run_test=job.run_test,
        status=TestExecution.ExecutionStatus.RUNNING,
    )
    job.test_execution = test_execution
    job.save(update_fields=["test_execution", "updated_at"])
    attempt.refresh_from_db()
    scenario_reg = HostedHarnessScenario.no_workspace_objects.get(
        job=job, scenario_key="scenario-base"
    )
    return job, attempt, scenario_reg


def _create_execution(job, scenario_reg, *, exec_key: str, trial_index: int):
    call = CallExecution.no_workspace_objects.create(
        test_execution=job.test_execution,
        scenario=scenario_reg.scenario,
    )
    return HostedHarnessExecution.no_workspace_objects.create(
        job=job,
        source_scenario=scenario_reg,
        execution_key=exec_key,
        trial_index=trial_index,
        call_execution=call,
    )


def _signed_receipt_body(
    attempt,
    *,
    scenario_id,
    scenario_key: str,
    status: str = "passed",
    policy_calls: int = 0,
) -> dict:
    now = datetime.now(UTC).isoformat()
    body = {
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "scenario_id": str(scenario_id),
        "scenario_key": scenario_key,
        "status": status,
        "call": {
            "started_at": now,
            "ended_at": now,
            "policy_calls": policy_calls,
            "policy_attempted_calls": policy_calls,
        },
        "artifacts": [],
    }
    body["digest"] = canonical_digest(body)
    return body


def _usage_record(scenario_key: str, amount: int = 10) -> dict:
    return {
        "id": str(uuid4()),
        "action": "text_call",
        "scenario_key": scenario_key,
        "amount": amount,
        "funding": "platform",
        "occurred_at": datetime.now(UTC).isoformat(),
        "outcome": "completed",
    }


def _seed_execution_receipts(
    job, attempt, scenario_reg, count: int, start_idx: int = 0
):
    records = []
    for idx in range(start_idx, start_idx + count):
        exec_key = f"exec-{idx}"
        execution = _create_execution(
            job, scenario_reg, exec_key=exec_key, trial_index=idx + 1
        )
        HostedHarnessReceipt.no_workspace_objects.create(
            job=job,
            attempt=attempt,
            scenario=scenario_reg,
            execution=execution,
            attempt_number=attempt.attempt_number,
            digest=f"sha256:{idx:064x}",
            status="passed",
            body={"status": "passed", "call": {"duration_seconds": 1.0}},
        )
        records.append(_usage_record(exec_key, amount=10))
    return records


@pytest.mark.django_db
def test_harness_consumption_query_count_is_constant_with_execution_receipts(
    organization,
):
    job, attempt, scenario_reg = _setup_provisioned_job(organization)

    records = _seed_execution_receipts(job, attempt, scenario_reg, count=3, start_idx=0)
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "operation": "report",
        "records": list(records),
    }
    attempt.save(update_fields=["usage_report", "updated_at"])

    with CaptureQueriesContext(connection) as small_ctx:
        small_used = harness_usage.harness_consumption(job)

    assert small_used is not None
    assert small_used["text_sim_tokens"] == 30

    records.extend(
        _seed_execution_receipts(job, attempt, scenario_reg, count=12, start_idx=3)
    )
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "operation": "report",
        "records": list(records),
    }
    attempt.save(update_fields=["usage_report", "updated_at"])

    with CaptureQueriesContext(connection) as large_ctx:
        large_used = harness_usage.harness_consumption(job)

    assert large_used is not None
    assert large_used["text_sim_tokens"] == 150
    assert len(large_ctx) == len(small_ctx), (
        f"expected constant query count across receipt volume, got "
        f"{len(small_ctx)} for 3 receipts vs {len(large_ctx)} for 15 receipts"
    )


@pytest.mark.django_db
def test_harness_consumption_skips_receipt_query_when_no_usage_reports(organization):
    job, attempt, scenario_reg = _setup_provisioned_job(organization)
    _seed_execution_receipts(job, attempt, scenario_reg, count=5, start_idx=0)

    with CaptureQueriesContext(connection) as ctx:
        used = harness_usage.harness_consumption(job)

    assert used is None
    receipt_queries = [
        q["sql"] for q in ctx if "simulate_hosted_harness_receipt" in q["sql"]
    ]
    assert receipt_queries == []


@pytest.mark.django_db
def test_event_and_receipt_ingestion_lock_only_attempt_row(organization):
    job, attempt, scenario_reg = _setup_provisioned_job(organization)
    _create_execution(job, scenario_reg, exec_key="exec-lock-1", trial_index=1)

    event_payload = {"message": "running"}
    now_dt = datetime.now(UTC)
    event = {
        "event_id": str(uuid4()),
        "job_id": str(attempt.job_id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "sequence": 1,
        "type": "log",
        "stage": "running",
        "emitted_at": now_dt,
        "payload": event_payload,
        "digest": canonical_digest(event_payload),
    }
    with CaptureQueriesContext(connection) as event_ctx:
        ingest_event_batch(attempt, [event])

    attempt_lock_sql = [
        q["sql"]
        for q in event_ctx
        if "simulate_hosted_harness_attempt" in q["sql"] and "FOR UPDATE" in q["sql"]
    ]
    assert attempt_lock_sql
    assert all(
        'FOR UPDATE OF "simulate_hosted_harness_attempt"' in sql
        for sql in attempt_lock_sql
    )
    job_lock_sql = [
        q["sql"]
        for q in event_ctx
        if 'FROM "simulate_hosted_harness_job"' in q["sql"] and "FOR UPDATE" in q["sql"]
    ]
    assert job_lock_sql == []

    body = _signed_receipt_body(
        attempt, scenario_id=scenario_reg.scenario_id, scenario_key="exec-lock-1"
    )
    with CaptureQueriesContext(connection) as receipt_ctx:
        _, created = ingest_result_receipt(
            attempt, body, digest_body=body, replay_usage=False
        )

    assert created is True
    receipt_attempt_locks = [
        q["sql"]
        for q in receipt_ctx
        if "simulate_hosted_harness_attempt" in q["sql"] and "FOR UPDATE" in q["sql"]
    ]
    assert receipt_attempt_locks
    assert all(
        'FOR UPDATE OF "simulate_hosted_harness_attempt"' in sql
        for sql in receipt_attempt_locks
    )


@pytest.mark.django_db
def test_ingest_result_receipt_skips_policy_scan_after_routed_receipt_seen(
    organization,
):
    job, attempt, scenario_reg = _setup_provisioned_job(
        organization,
        payload_override={
            "metadata": {
                "policy_endpoint": "https://trainer.invalid/v1",
                "execution_manifest": ["exec-rl-0", "exec-rl-1", "exec-rl-2"],
            }
        },
    )
    job.split = TaskSplit.TRAIN
    job.save(update_fields=["split", "updated_at"])
    for idx in range(3):
        _create_execution(
            job, scenario_reg, exec_key=f"exec-rl-{idx}", trial_index=idx + 1
        )

    first_body = _signed_receipt_body(
        attempt,
        scenario_id=scenario_reg.scenario_id,
        scenario_key="exec-rl-0",
        policy_calls=1,
    )
    ingest_result_receipt(
        attempt, first_body, digest_body=first_body, replay_usage=False
    )

    job.refresh_from_db()
    assert (job.payload.get("metadata") or {}).get("policy_routed_seen") is True

    with CaptureQueriesContext(connection) as direct_ctx:
        assert rl_runs.fail_fast_if_policy_not_routed(job) is None
    assert len(direct_ctx) == 0

    second_body = _signed_receipt_body(
        attempt,
        scenario_id=scenario_reg.scenario_id,
        scenario_key="exec-rl-1",
        policy_calls=1,
    )
    with CaptureQueriesContext(connection) as second_ctx:
        ingest_result_receipt(
            attempt, second_body, digest_body=second_body, replay_usage=False
        )

    policy_scan_queries = [
        q["sql"]
        for q in second_ctx
        if q["sql"].lstrip().startswith("SELECT")
        and "simulate_hosted_harness_receipt" in q["sql"]
        and "policy_calls" in q["sql"]
    ]
    assert policy_scan_queries == []

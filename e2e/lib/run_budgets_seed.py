"""Seed real finalized basis runs and a stopped-at-limit run for SIM-E2E-070.

Uses the product's own ``create_selected_harness_run`` and ``register_attempt``
services so every HostedHarnessJob, HostedHarnessExecution, HostedHarnessAttempt,
HostedHarnessReceipt, TestExecution, and CallExecution row matches production
invariants without running a live simulation sandbox.

Every row belongs to the seeded Environment's organization and workspace.
Prints one JSON line with the stopped run's identifiers.
"""

import json
import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from uuid import uuid4

os.environ.setdefault("DJANGO_SETTINGS_MODULE", "tfc.settings.e2e")
import django

django.setup()

from django.conf import settings
from django.utils import timezone

from simulate.models import (
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.services.hosted_harness import (
    create_selected_harness_run,
    register_attempt,
)
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)


def _usage_record(scenario_key: str, amount: float) -> dict:
    return {
        "id": str(uuid4()),
        "action": "text_call",
        "scenario_key": scenario_key,
        "amount": amount,
        "funding": "platform",
        "occurred_at": datetime.now(UTC).isoformat(),
        "outcome": "completed",
    }


def _seed_basis_run(
    environment: HostedHarnessJob,
    scenario_keys: list[str],
    grading_snapshot: dict,
    *,
    sim_usd: Decimal,
    eval_usd: Decimal,
    minutes_ago: int,
) -> HostedHarnessJob:
    now = timezone.now()
    finished_at = now - timedelta(minutes=minutes_ago)
    base_url = getattr(settings, "HARNESS_PUBLIC_BASE_URL", "") or "http://backend:8000"

    run, _ = create_selected_harness_run(
        environment,
        scenario_keys=scenario_keys,
        trials=1,
        idempotency_key=f"e2e-budget-basis-{uuid4()}",
        apply_policy=False,
    )
    attempt = register_attempt(run.id, endpoint_base_url=base_url).attempt

    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=run)
        .select_related("source_scenario")
        .order_by("execution_key")
    )
    usage_records = []
    for idx, ex in enumerate(executions, start=1):
        HostedHarnessReceipt.no_workspace_objects.create(
            job=run,
            attempt=attempt,
            scenario=ex.source_scenario,
            execution=ex,
            attempt_number=attempt.attempt_number,
            digest=f"sha256:{uuid4().hex}{idx:032x}",
            status="passed",
            body={"status": "passed", "call": {"duration_ms": 1200}, "failure": None},
        )
        usage_records.append(_usage_record(ex.execution_key, 60_000))

    attempt.provider_ref = f"sandbox-basis-{run.id.hex[:8]}"
    attempt.terminal_stage = "completed"
    attempt.terminal_event_received = True
    attempt.cleanup_verified_at = finished_at
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "operation": "report",
        "records": usage_records,
    }
    attempt.save(
        update_fields=[
            "provider_ref",
            "terminal_stage",
            "terminal_event_received",
            "cleanup_verified_at",
            "usage_report",
            "updated_at",
        ]
    )

    for call in CallExecution.no_workspace_objects.filter(
        test_execution_id=run.test_execution_id
    ):
        call.status = CallExecution.CallStatus.COMPLETED
        call.completed_at = finished_at
        call.eval_outputs = {"looked_up": {"output_bool": True}}
        call.call_metadata = {**(call.call_metadata or {}), "eval_completed": True}
        call.save(
            update_fields=["status", "completed_at", "eval_outputs", "call_metadata"]
        )

    TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
        status=TestExecution.ExecutionStatus.COMPLETED,
        execution_metadata={GRADING_SNAPSHOT_KEY: grading_snapshot},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(
        state=HostedHarnessJob.State.COMPLETED,
        current_stage="completed",
        fix_cost_usd=sim_usd,
        fix_eval_cost_usd=eval_usd,
        final_usd=(sim_usd + eval_usd).quantize(Decimal("0.0001")),
        cost_final_at=finished_at,
    )
    return run


def main() -> None:
    environment = HostedHarnessJob.no_workspace_objects.select_related("run_test").get(
        id=os.environ["SEED_ENVIRONMENT_ID"]
    )
    scenario_keys = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=environment)
        .order_by("scenario_key")
        .values_list("scenario_key", flat=True)
    )
    if len(scenario_keys) < 6:
        raise RuntimeError(f"Expected >= 6 scenarios, got {len(scenario_keys)}")

    grading_snapshot = (
        build_grading_snapshot(environment.run_test)
        if environment.run_test_id and environment.run_test is not None
        else {"eval_hashes": {}, "enable_tool_evaluation": False}
    )

    # One simulation credit is $1.00, so each figure below is the same in dollars and credits.
    # Basis run 1: $72 sim + $18 eval = 90 credits across 6 calls (15 cr/call).
    _seed_basis_run(
        environment,
        scenario_keys,
        grading_snapshot,
        sim_usd=Decimal("72.0000"),
        eval_usd=Decimal("18.0000"),
        minutes_ago=60,
    )
    # Basis run 2: $114 sim + $36 eval = 150 credits across 6 calls (25 cr/call).
    _seed_basis_run(
        environment,
        scenario_keys,
        grading_snapshot,
        sim_usd=Decimal("114.0000"),
        eval_usd=Decimal("36.0000"),
        minutes_ago=30,
    )

    # Stopped-at-limit run: 4 completed calls ($96 = 96 cr simulation, plus $28 = 28 cr
    # evaluations -> 124 credits total; initial final_usd = $120 = 120 credits,
    # late-usage adjustment +4 credits) and 2 calls not started
    # (usage_exhausted). Has only 4 billable receipts (< MIN_BASIS_CALLS=5), so
    # estimate_run skips it and keeps the clean 90-150 credit range from the 2 basis runs.
    now = timezone.now()
    base_url = getattr(settings, "HARNESS_PUBLIC_BASE_URL", "") or "http://backend:8000"
    stopped, _ = create_selected_harness_run(
        environment,
        scenario_keys=scenario_keys,
        trials=1,
        idempotency_key=f"e2e-budget-stopped-{uuid4()}",
        apply_policy=False,
    )
    attempt = register_attempt(stopped.id, endpoint_base_url=base_url).attempt
    executions = list(
        HostedHarnessExecution.no_workspace_objects.filter(job=stopped)
        .select_related("source_scenario")
        .order_by("execution_key")
    )
    calls = list(
        CallExecution.no_workspace_objects.filter(
            test_execution_id=stopped.test_execution_id
        ).order_by("created_at", "id")
    )
    calls_by_key = {
        (c.call_metadata or {}).get("harness_scenario_key"): c for c in calls
    }

    usage_records = []
    for idx, ex in enumerate(executions):
        key = ex.source_scenario.scenario_key if ex.source_scenario else None
        call = calls_by_key.get(key) or (calls[idx] if idx < len(calls) else None)
        if idx < 4:
            HostedHarnessReceipt.no_workspace_objects.create(
                job=stopped,
                attempt=attempt,
                scenario=ex.source_scenario,
                execution=ex,
                attempt_number=attempt.attempt_number,
                digest=f"sha256:{uuid4().hex}{idx:032x}",
                status="passed",
                body={
                    "status": "passed",
                    "call": {"duration_ms": 1400},
                    "failure": None,
                },
            )
            usage_records.append(_usage_record(ex.execution_key, 120_000))
            if call is not None:
                call.status = CallExecution.CallStatus.COMPLETED
                call.completed_at = now - timedelta(minutes=16)
                call.eval_outputs = {"looked_up": {"output_bool": True}}
                call.call_metadata = {
                    **(call.call_metadata or {}),
                    "eval_completed": True,
                }
                call.save(
                    update_fields=[
                        "status",
                        "completed_at",
                        "eval_outputs",
                        "call_metadata",
                    ]
                )
        else:
            receipt_body = {
                "status": "errored",
                "call": None,
                "failure": {
                    "domain": "platform_sync",
                    "code": "usage_exhausted",
                    "message": "Run credit limit reached",
                },
            }
            HostedHarnessReceipt.no_workspace_objects.create(
                job=stopped,
                attempt=attempt,
                scenario=ex.source_scenario,
                execution=ex,
                attempt_number=attempt.attempt_number,
                digest=f"sha256:{uuid4().hex}{idx:032x}",
                status="errored",
                body=receipt_body,
            )
            if call is not None:
                call.status = CallExecution.CallStatus.CANCELLED
                call.completed_at = now - timedelta(minutes=15)
                call.call_metadata = {
                    **(call.call_metadata or {}),
                    "hosted_harness_receipt": receipt_body,
                }
                call.save(update_fields=["status", "completed_at", "call_metadata"])

    attempt.provider_ref = f"sandbox-stopped-{stopped.id.hex[:8]}"
    attempt.terminal_stage = "failed"
    attempt.terminal_event_received = True
    attempt.cleanup_verified_at = now - timedelta(minutes=12)
    attempt.usage_report = {
        "schema_version": "futureagi.harness-usage.v1",
        "operation": "report",
        "records": usage_records,
    }
    attempt.save(
        update_fields=[
            "provider_ref",
            "terminal_stage",
            "terminal_event_received",
            "cleanup_verified_at",
            "usage_report",
            "updated_at",
        ]
    )

    TestExecution.no_workspace_objects.filter(id=stopped.test_execution_id).update(
        status=TestExecution.ExecutionStatus.FAILED,
        execution_metadata={GRADING_SNAPSHOT_KEY: grading_snapshot},
    )
    HostedHarnessJob.no_workspace_objects.filter(id=stopped.id).update(
        state=HostedHarnessJob.State.FAILED,
        current_stage="failed",
        max_credits=120,
        limit_reached_at=now - timedelta(minutes=15),
        fix_cost_usd=Decimal("96.0000"),
        fix_eval_cost_usd=Decimal("28.0000"),
        final_usd=Decimal("120.0000"),
        cost_final_at=now - timedelta(minutes=10),
        cost_adjusted_at=now - timedelta(minutes=2),
    )

    print(
        json.dumps(
            {
                "stoppedJobId": str(stopped.id),
                "stoppedRunTestId": str(stopped.run_test_id),
                "stoppedTestExecutionId": str(stopped.test_execution_id),
            }
        )
    )


main()

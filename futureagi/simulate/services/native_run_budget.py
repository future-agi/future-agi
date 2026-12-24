"""Per-run credit budget enforcement and resume recovery for native voice runs."""

from __future__ import annotations

import copy
import logging
import uuid
from collections.abc import Callable
from decimal import Decimal
from typing import Any

from django.db import transaction
from django.utils import timezone

from simulate.models import CallExecution, TestExecution
from simulate.models.run_test import CreateCallExecution
from simulate.selectors.run_resume import (
    RESUMES,
    SETTLED_RUN_STATUSES,
    native_stopped_by_usage_limit,
    native_unfinished_calls,
)
from simulate.services.call_rerun import (
    clear_call_for_rerun,
    has_active_eval_only_rerun,
)
from simulate.services.credit_cap_migration import RUN_BUDGET_UNIT_USD
from simulate.services.harness_usage import (
    NATIVE_RUN_BUDGET_KEY,
    credits_of,
    is_cloud_billing_active,
    native_sim_usd,
    resolve_run_limit,
)
from simulate.services.hosted_harness import HostedHarnessError

logger = logging.getLogger(__name__)


def _execution_org_id_from_model(execution: TestExecution) -> str | None:
    if getattr(execution, "run_test_id", None) and getattr(execution, "run_test", None):
        raw_org = getattr(execution.run_test, "organization_id", None)
        if raw_org:
            return str(raw_org)
    if getattr(execution, "agent_definition_id", None) and getattr(
        execution, "agent_definition", None
    ):
        raw_org = getattr(execution.agent_definition, "organization_id", None)
        if raw_org:
            return str(raw_org)
    return None


def _native_spent_credits(
    execution_id: Any,
    budget: dict[str, Any],
    *,
    org_id: str | None = None,
) -> float:
    """Derive current list-rate credits spent for a native run inside a savepoint.

    Fails closed (`422 usage_check_failed`) if pricing or DB reads raise.
    """
    try:
        with transaction.atomic():
            sim_usd, _ = native_sim_usd(execution_id, org_id=org_id)
            eval_usd = Decimal(str(budget.get("eval_cost_usd") or "0")).quantize(
                Decimal("0.0001")
            )
            return credits_of(sim_usd + eval_usd)
    except Exception as exc:
        logger.exception(
            "native_run_credit_spend_check_failed test_execution_id=%s",
            execution_id,
        )
        raise HostedHarnessError(
            "usage_check_failed",
            "Unable to verify run credit spend right now.",
            status_code=422,
        ) from exc


def prepare_native_chosen_call_rerun(test_execution_id: Any) -> None:
    """Lock a native run, enforce its credit limit before chosen calls re-run, and
    clear finalized cost markers atomically so concurrent eval accrual cannot race."""
    with transaction.atomic():
        execution = (
            TestExecution.no_workspace_objects.select_for_update()
            .filter(id=test_execution_id)
            .first()
        )
        if execution is None:
            return
        metadata = dict(execution.execution_metadata or {})
        raw_budget = metadata.get(NATIVE_RUN_BUDGET_KEY)
        if not isinstance(raw_budget, dict):
            return
        budget = dict(raw_budget)
        max_credits = budget.get("max_credits")
        if max_credits is not None and is_cloud_billing_active():
            if budget.get("limit_reached_at"):
                raise HostedHarnessError(
                    "run_limit_reached",
                    "This run reached its credit limit. Raise the limit to continue.",
                    status_code=409,
                )
            spent_credits = _native_spent_credits(
                execution.id,
                budget,
                org_id=_execution_org_id_from_model(execution),
            )
            if spent_credits >= max_credits:
                raise HostedHarnessError(
                    "run_limit_reached",
                    "This run reached its credit limit. Raise the limit to continue.",
                    status_code=409,
                )
        budget.pop("usage_limit", None)
        budget["cost_final_at"] = None
        budget["final_usd"] = None
        budget["cost_adjusted_at"] = None
        metadata[NATIVE_RUN_BUDGET_KEY] = budget
        execution.execution_metadata = metadata
        execution.save(update_fields=["execution_metadata", "updated_at"])


def resume_native_voice_run(
    test_execution: TestExecution,
    *,
    user: Any,
    organization: Any,
    max_credits: int | None = None,
    create_rerun_call_execution: Callable[[CallExecution], Any],
) -> list[uuid.UUID]:
    """Resume unstarted (usage-refused) calls of a native voice run, optionally
    raising its credit limit first.

    If Temporal dispatch fails after committing the state transition, restores the run
    to a settled FAILED state with `usage_exhausted` preserved on the unstarted calls
    so the caller receives a retryable 503 and can retry immediately.
    """
    from simulate.temporal.client import rerun_call_executions

    with transaction.atomic():
        execution = TestExecution.no_workspace_objects.select_for_update().get(
            id=test_execution.id
        )
        if execution.status not in SETTLED_RUN_STATUSES or has_active_eval_only_rerun(
            execution.execution_metadata, now=timezone.now()
        ):
            raise HostedHarnessError(
                "rerun_in_progress",
                "this run is still running or grading; resume it once it finishes",
                status_code=409,
            )
        unfinished = native_unfinished_calls(execution)
        if not unfinished:
            raise HostedHarnessError(
                "nothing_to_resume",
                "every call of this run finished",
                status_code=409,
            )
        stopped_by = native_stopped_by_usage_limit(execution)
        metadata = dict(execution.execution_metadata or {})
        raw_budget = metadata.get(NATIVE_RUN_BUDGET_KEY)
        previous_budget = (
            copy.deepcopy(raw_budget) if isinstance(raw_budget, dict) else None
        )
        previous_resumes_len = len(metadata.get(RESUMES) or [])
        prior_call_statuses = {call.id: call.status for call in unfinished}
        budget = dict(raw_budget or {})

        org_id = str(organization.id) if getattr(organization, "id", None) else None

        if max_credits is not None:
            if not is_cloud_billing_active():
                raise HostedHarnessError(
                    "run_limit_unavailable",
                    "Run credit limits are only available with cloud billing.",
                    status_code=422,
                )
            spent = _native_spent_credits(execution.id, budget, org_id=org_id)
            if max_credits <= spent:
                raise HostedHarnessError(
                    "run_limit_too_low",
                    f"Raise the limit above the {spent:g} credits already used.",
                    status_code=422,
                    details={"current_usage": spent},
                )
            resolved_limit = resolve_run_limit(
                execution.run_test.workspace_id,
                max_credits,
                apply_policy=True,
                voice=True,
                org_id=org_id,
            )
            # A legacy $0.01-credit limit resolves below what was sent; the limit
            # it resolves to must still be above the spend.
            if resolved_limit is not None and resolved_limit <= spent:
                raise HostedHarnessError(
                    "run_limit_too_low",
                    f"Raise the limit above the {spent:g} credits already used.",
                    status_code=422,
                    details={"current_usage": spent},
                )
            from simulate.services.harness_usage import json_credit_value

            budget["max_credits"] = json_credit_value(resolved_limit)
            # The raised limit is in $1.00 credits; tag it so the cap migrator
            # never rescales it as a legacy $0.01 value.
            budget["unit"] = RUN_BUDGET_UNIT_USD
            budget["limit_reached_at"] = None
        else:
            if stopped_by == "run_limit":
                raise HostedHarnessError(
                    "run_limit_reached",
                    "Raise the limit to continue.",
                    status_code=409,
                )
            if budget.get("max_credits") is not None and is_cloud_billing_active():
                spent = _native_spent_credits(execution.id, budget, org_id=org_id)
                if spent >= budget["max_credits"]:
                    raise HostedHarnessError(
                        "run_limit_reached",
                        "Raise the limit to continue.",
                        status_code=409,
                    )

        budget.pop("usage_limit", None)
        budget["cost_final_at"] = None
        budget["final_usd"] = None
        budget["cost_adjusted_at"] = None
        metadata[NATIVE_RUN_BUDGET_KEY] = budget
        call_ids: list[uuid.UUID] = []
        for call_execution in unfinished:
            clear_call_for_rerun(call_execution, clear_metadata=False)
            call_meta = dict(call_execution.call_metadata or {})
            call_meta.pop("failure_code", None)
            call_meta.pop("failure_domain", None)
            call_execution.call_metadata = call_meta
            call_execution.status = CallExecution.CallStatus.PENDING
            call_execution.save()
            create_rerun_call_execution(call_execution)
            call_ids.append(call_execution.id)

        metadata[RESUMES] = [
            *(metadata.get(RESUMES) or []),
            {
                "at": timezone.now().isoformat(),
                "by": str(user.id) if user is not None else None,
                "calls": len(call_ids),
            },
        ]
        execution.execution_metadata = metadata
        execution.status = TestExecution.ExecutionStatus.RUNNING
        execution.completed_at = None
        execution.error_reason = None
        execution.save(
            update_fields=[
                "execution_metadata",
                "status",
                "completed_at",
                "error_reason",
                "updated_at",
            ]
        )

    workspace_id = execution.run_test.workspace_id
    try:
        rerun_result = rerun_call_executions(
            test_execution_id=str(execution.id),
            call_execution_ids=[str(cid) for cid in call_ids],
            org_id=str(organization.id),
            workspace_id=str(workspace_id) if workspace_id else "",
            eval_only=False,
            active_workflow_id=metadata.get("active_rerun_workflow_id"),
        )
    except Exception as exc:
        logger.exception(
            "native_voice_resume_dispatch_failed test_execution_id=%s",
            execution.id,
        )
        now = timezone.now()
        with transaction.atomic():
            CreateCallExecution.objects.filter(call_execution_id__in=call_ids).delete()
            locked_exec = TestExecution.no_workspace_objects.select_for_update().get(
                id=execution.id
            )
            for call in CallExecution.no_workspace_objects.select_for_update().filter(
                id__in=call_ids
            ):
                call_meta = dict(call.call_metadata or {})
                call_meta["failure_code"] = "usage_exhausted"
                call_meta["failure_domain"] = "platform_sync"
                call.call_metadata = call_meta
                call.status = prior_call_statuses.get(
                    call.id, CallExecution.CallStatus.CANCELLED
                )
                call.ended_reason = "Native voice resume could not be scheduled."
                call.ended_at = now
                call.save(
                    update_fields=[
                        "status",
                        "call_metadata",
                        "ended_reason",
                        "ended_at",
                        "updated_at",
                    ]
                )
            locked_meta = dict(locked_exec.execution_metadata or {})
            locked_resumes = list(locked_meta.get(RESUMES) or [])
            locked_meta[RESUMES] = locked_resumes[:previous_resumes_len]
            if previous_budget is not None:
                restored_budget = copy.deepcopy(previous_budget)
                current_budget = locked_meta.get(NATIVE_RUN_BUDGET_KEY)
                if (
                    isinstance(current_budget, dict)
                    and current_budget.get("eval_cost_usd") is not None
                ):
                    restored_budget["eval_cost_usd"] = current_budget["eval_cost_usd"]
                locked_meta[NATIVE_RUN_BUDGET_KEY] = restored_budget
            locked_exec.execution_metadata = locked_meta
            update_fields = ["execution_metadata", "updated_at"]
            if not has_active_eval_only_rerun(locked_meta, now=now):
                locked_exec.status = TestExecution.ExecutionStatus.FAILED
                locked_exec.completed_at = now
                locked_exec.error_reason = "Native voice resume could not be scheduled."
                update_fields.extend(["status", "completed_at", "error_reason"])
            locked_exec.save(update_fields=update_fields)
        raise HostedHarnessError(
            "scheduler_unavailable",
            "Native voice resume could not be scheduled.",
            status_code=503,
            retryable=True,
        ) from exc

    if (
        isinstance(rerun_result, dict)
        and not rerun_result.get("merged")
        and rerun_result.get("workflow_id")
    ):
        with transaction.atomic():
            locked_exec = TestExecution.no_workspace_objects.select_for_update().get(
                id=execution.id
            )
            locked_meta = dict(locked_exec.execution_metadata or {})
            if not has_active_eval_only_rerun(locked_meta, now=timezone.now()):
                locked_meta["active_rerun_workflow_id"] = rerun_result["workflow_id"]
                locked_exec.execution_metadata = locked_meta
                locked_exec.save(update_fields=["execution_metadata", "updated_at"])
    return call_ids

"""Read-only selectors for run-level share links and public shared run reports."""

from __future__ import annotations

import hashlib
import logging
import math
import uuid
from collections.abc import Iterable, Mapping
from datetime import datetime
from typing import Any, TypedDict, cast

from django.core.cache import cache
from django.core.exceptions import ObjectDoesNotExist
from django.db import transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.constants.live_view import (
    TERMINAL_LIVE_RUN_STATUSES,
    LiveRunStatus,
    LiveTrialState,
    LiveTrialVerdict,
)
from simulate.models import (
    CallExecution,
    HarnessSuiteMember,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    RunStopRecord,
    SimulateEvalConfig,
    SimulationRunShareLink,
    TestExecution,
)
from simulate.selectors.live_run import _resolve_scored_receipt_verdict
from simulate.selectors.live_run_status import (
    derive_canceled_live_run_status,
    fallback_transcript_turn_counts,
    resolve_call_scenario_name,
    resolve_call_turn_count,
)
from simulate.selectors.run_resume import _pinned_scenario_docs
from simulate.selectors.runs import user_runs
from simulate.serializers.hosted_harness import HARNESS_FAILURE_DOMAINS
from simulate.services.harness_cancel import (
    RunStop,
    cancel_status,
    stop_history,
)
from simulate.services.harness_environment import environment_name
from simulate.services.harness_provider import request_workspace
from simulate.services.harness_versioning.read import run_version_labels
from simulate.services.hosted_harness import (
    PLATFORM_FAILURE_DOMAINS,
    current_receipt_filter,
)
from simulate.services.run_results_v3 import (
    call_outcome,
    call_scenario_sources,
    row_level_columns,
)
from tfc.middleware.workspace_context import (
    get_current_organization,
    get_current_user,
    get_current_workspace,
    set_workspace_context,
)

_HARNESS_FAILURE_DOMAIN_SET = frozenset(HARNESS_FAILURE_DOMAINS)
_INTERRUPTED_FAILURE_DOMAINS = frozenset(
    set(PLATFORM_FAILURE_DOMAINS) | {"environment", "simulator"}
)

logger = logging.getLogger(__name__)

SHARED_RUN_REPORT_CACHE_TTL_SECONDS = 15
_SHARED_RUN_REPORT_CACHE_VERSION = "v1"
_TERMINAL_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)

_SETTLED_EXECUTION_STATUSES = frozenset(
    {
        TestExecution.ExecutionStatus.COMPLETED,
        TestExecution.ExecutionStatus.FAILED,
        TestExecution.ExecutionStatus.CANCELLED,
    }
)

_QUEUED_JOB_STATES = frozenset(
    {
        HostedHarnessJob.State.RECEIVED,
        HostedHarnessJob.State.QUEUED,
        HostedHarnessJob.State.ADMITTED,
        HostedHarnessJob.State.PROVISIONING,
        HostedHarnessJob.State.RETRY_WAIT,
        HostedHarnessJob.State.PARKED,
    }
)

_ENDED_REASON_TEXT_BY_CODE: dict[str, str] = {
    "user_canceled": "Stopped before this trial finished.",
    "provider_rate_limited": "Provider rate-limited calls and interrupted this trial.",
    "sandbox_disappeared": "The run environment disappeared before this trial finished.",
    "sandbox_unreachable": "The run environment became unreachable.",
    "sandbox_launch_failed": "Didn't start — the environment wasn't ready.",
    "hosted_launch_failed": "Didn't start — the environment wasn't ready.",
    "scheduler_unavailable": "Didn't start — the run scheduler was unavailable.",
    "agent_exited_before_ready": "The agent exited before becoming ready.",
    "target_agent_stalled": "The agent stopped responding during the trial.",
    "result_not_received": "The trial ended before its result was recorded.",
    "terminal_delivery_incomplete": "The trial result was not delivered before shutdown.",
    "actor_missing": "Trial could not be graded because a required actor was missing.",
    "evidence_missing": "Trial could not be graded because required tool evidence was missing.",
    "worker_limits_not_enforced": "Trial could not be graded because worker limits were not enforced.",
    "agent_failed": "The agent failed during the trial.",
    "no_score": "Trial finished without a score.",
    "inconclusive": "Trial finished with an inconclusive result.",
    "not_started": "Didn't start before the run ended.",
    "trial_interrupted": "Interrupted before the trial finished.",
    "unknown_failure": "Interrupted before the trial finished.",
}
_ALLOWED_PUBLIC_FAILURE_CODES = frozenset(_ENDED_REASON_TEXT_BY_CODE)

_ENDED_REASON_TEXT_BY_DOMAIN: dict[str, str] = {
    "agent": "The agent failed during the trial.",
    "connectivity": "Interrupted by a connectivity failure.",
    "infrastructure": "Interrupted by an infrastructure failure.",
    "environment": "Didn't start — the environment encountered an error.",
    "simulator": "Interrupted by a simulator error.",
    "grading": "Trial finished but could not be graded.",
    "platform_sync": "Interrupted while syncing trial state.",
    "artifact": "Trial finished with missing evidence artifacts.",
}


class SharedRunVersions(TypedDict):
    agent_label: str | None
    environment_label: str | None
    suite_label: str | None


class SharedRunCounts(TypedDict):
    total: int
    queued: int
    running: int
    grading: int
    done: int
    passed: int
    failed: int
    not_scored: int
    interrupted: int
    not_started: int


class SharedRunCriticalCounts(TypedDict):
    total: int
    passed: int
    failed: int


class SharedTrialEndedReason(TypedDict):
    code: str
    domain: str
    text: str


class SharedTrialRow(TypedDict):
    call_execution_id: str
    scenario_id: str | None
    scenario_key: str
    scenario_name: str
    persona_label: str | None
    trial_index: int
    critical: bool
    state: str
    verdict: str | None
    ended_reason: SharedTrialEndedReason | None
    started_at: datetime | None
    ended_at: datetime | None
    duration_ms: int | None
    turn_count: int


class SharedRunReportData(TypedDict):
    test_execution_id: str
    environment_name: str
    ordinal: int
    status: str
    started_at: datetime | None
    ended_at: datetime | None
    versions: SharedRunVersions
    counts: SharedRunCounts
    critical: SharedRunCriticalCounts
    stops: list[RunStop]
    trials: list[SharedTrialRow]
    shared_at: datetime
    expires_at: datetime | None


def hosted_job_for_execution(execution: TestExecution) -> HostedHarnessJob | None:
    """Return the linked HostedHarnessJob if present, without raising on absence."""
    try:
        return cast(HostedHarnessJob | None, execution.hosted_harness_job)
    except ObjectDoesNotExist:
        return None


def _relation_workspace_filter(relation_prefix: str, workspace: Any) -> Q:
    if workspace is None:
        return Q(**{f"{relation_prefix}__workspace__isnull": True})
    workspace_query = Q(**{f"{relation_prefix}__workspace": workspace})
    if getattr(workspace, "is_default", False):
        workspace_query |= Q(
            **{
                f"{relation_prefix}__workspace__is_default": True,
                f"{relation_prefix}__workspace__organization_id": workspace.organization_id,
            }
        ) | Q(**{f"{relation_prefix}__workspace__isnull": True})
    return workspace_query


def scoped_test_execution_for_share(
    request: Any, test_execution_id: Any
) -> TestExecution | None:
    """Resolve an execution scoped explicitly to the request's organization and workspace."""
    organization = getattr(request, "organization", None) or getattr(
        getattr(request, "user", None), "organization", None
    )
    if organization is None:
        return None
    workspace = request_workspace(request)
    run_test_scope = _relation_workspace_filter("run_test", workspace)
    job_scope = Q(hosted_harness_job__isnull=True) | _relation_workspace_filter(
        "hosted_harness_job", workspace
    )
    return cast(
        TestExecution | None,
        TestExecution.no_workspace_objects.select_related(
            "run_test",
            "run_test__organization",
            "run_test__workspace",
            "agent_version",
            "run_test__agent_version",
            "hosted_harness_job",
            "hosted_harness_job__environment",
            "hosted_harness_job__agent_version",
        )
        .filter(
            run_test_scope,
            job_scope,
            id=test_execution_id,
            run_test__organization=organization,
            run_test__deleted=False,
        )
        .first(),
    )


def derive_run_status(
    execution: TestExecution, job: HostedHarnessJob | None
) -> LiveRunStatus:
    """Derive canonical LiveRunStatus without storing a parallel run state machine."""
    if job is not None:
        if (
            job.state != HostedHarnessJob.State.COMPLETED
            and cancel_status(job) == RunStopRecord.Status.CLEANUP_FAILED.value
        ):
            return LiveRunStatus.CLEANUP_FAILED
        if (
            job.state == HostedHarnessJob.State.CLEANING_UP
            and job.cancel_requested_at is not None
        ):
            return LiveRunStatus.STOP_REQUESTED
        if job.state in _QUEUED_JOB_STATES:
            return LiveRunStatus.QUEUED
        if job.state in {
            HostedHarnessJob.State.RUNNING,
            HostedHarnessJob.State.FINALIZING,
            HostedHarnessJob.State.CLEANING_UP,
        }:
            return LiveRunStatus.RUNNING

        if execution.status == TestExecution.ExecutionStatus.CANCELLING:
            return LiveRunStatus.STOP_REQUESTED
        if execution.status not in _SETTLED_EXECUTION_STATUSES:
            return LiveRunStatus.RUNNING

        if job.state == HostedHarnessJob.State.CANCELED:
            return derive_canceled_live_run_status(job)

        if job.state == HostedHarnessJob.State.COMPLETED:
            return LiveRunStatus.COMPLETED

        if job.state == HostedHarnessJob.State.FAILED:
            failure = job.failure if isinstance(job.failure, Mapping) else {}
            failure_domain = str(failure.get("domain") or "").strip().lower()
            if failure_domain in PLATFORM_FAILURE_DOMAINS:
                return LiveRunStatus.INTERRUPTED
            return LiveRunStatus.FAILED

    if execution.status == TestExecution.ExecutionStatus.PENDING:
        return LiveRunStatus.QUEUED
    if execution.status in {
        TestExecution.ExecutionStatus.RUNNING,
        TestExecution.ExecutionStatus.EVALUATING,
    }:
        return LiveRunStatus.RUNNING
    if execution.status == TestExecution.ExecutionStatus.CANCELLING:
        return LiveRunStatus.STOP_REQUESTED
    if execution.status == TestExecution.ExecutionStatus.COMPLETED:
        return LiveRunStatus.COMPLETED
    if execution.status == TestExecution.ExecutionStatus.CANCELLED:
        return LiveRunStatus.STOPPED
    return LiveRunStatus.FAILED


def is_run_terminal(execution: TestExecution, job: HostedHarnessJob | None) -> bool:
    """Return True only when the run has reached a terminal LiveRunStatus."""
    return derive_run_status(execution, job) in TERMINAL_LIVE_RUN_STATUSES


def get_active_run_share_link(
    test_execution: TestExecution, *, now: datetime | None = None
) -> SimulationRunShareLink | None:
    """Return the active, non-expired share link for a TestExecution, or None."""
    current_time = now or timezone.now()
    return cast(
        SimulationRunShareLink | None,
        SimulationRunShareLink.no_workspace_objects.filter(
            test_execution=test_execution,
            is_active=True,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=current_time))
        .order_by("-created_at")
        .first(),
    )


def shared_run_report_cache_key(token: str) -> str:
    digest = hashlib.sha256(token.encode("utf-8")).hexdigest()
    return f"simulate:shared-run:report:{_SHARED_RUN_REPORT_CACHE_VERSION}:{digest}"


def _delete_shared_run_report_cache_keys(tokens: tuple[str, ...]) -> None:
    if not tokens:
        return
    keys = [shared_run_report_cache_key(token) for token in tokens if token]
    if not keys:
        return
    try:
        cache.delete_many(keys)
    except Exception:
        logger.warning(
            "shared_run_report_cache_delete_failed",
            extra={"token_count": len(keys)},
            exc_info=True,
        )


def invalidate_shared_run_report_cache(tokens: Iterable[str]) -> None:
    """Evict cached public shared-run payloads immediately and again on transaction commit."""
    token_tuple = tuple(dict.fromkeys(token for token in tokens if token))
    if not token_tuple:
        return
    _delete_shared_run_report_cache_keys(token_tuple)
    transaction.on_commit(
        lambda: _delete_shared_run_report_cache_keys(token_tuple),
        robust=True,
    )


def get_cached_shared_run_report(
    token: str, *, now: datetime | None = None
) -> dict[str, Any] | None:
    """Return cached serialized public report if still enabled, unexpired, and terminal."""
    if not token or len(token) > 64:
        return None
    cache_key = shared_run_report_cache_key(token)
    try:
        cached = cache.get(cache_key)
    except Exception:
        logger.warning("shared_run_report_cache_read_failed", exc_info=True)
        return None
    if not isinstance(cached, dict):
        return None
    data = cached.get("data")
    org_id = cached.get("org_id")
    execution_id = cached.get("execution_id")
    if not isinstance(data, dict) or not org_id or not execution_id:
        return None
    from simulate.services.live_view_flag import live_view_enabled

    if not live_view_enabled(org=org_id):
        return None
    current_time = now or timezone.now()
    raw_expires = cached.get("expires_at")
    if isinstance(raw_expires, str) and raw_expires:
        expires_at = parse_datetime(raw_expires)
        if expires_at is None or expires_at <= current_time:
            _delete_shared_run_report_cache_keys((token,))
            return None
    status_row = cast(
        tuple[str, str | None, str | None] | None,
        TestExecution.no_workspace_objects.filter(
            id=execution_id,
            deleted=False,
            run_test__deleted=False,
        )
        .values_list(
            "status",
            "hosted_harness_job__state",
            "hosted_harness_job__cancel_confirmed_by",
        )
        .first(),
    )
    if status_row is None:
        _delete_shared_run_report_cache_keys((token,))
        return None
    exec_status, job_state, cancel_confirmed_by = status_row
    is_cleanup_failed = (
        job_state is not None
        and job_state != HostedHarnessJob.State.COMPLETED
        and cancel_confirmed_by == HostedHarnessJob.CancelConfirmation.CLEANUP_FAILED
    )
    if job_state is not None:
        if not is_cleanup_failed and (
            job_state not in _TERMINAL_JOB_STATES
            or exec_status not in _SETTLED_EXECUTION_STATUSES
        ):
            _delete_shared_run_report_cache_keys((token,))
            return None
    elif exec_status not in _SETTLED_EXECUTION_STATUSES:
        _delete_shared_run_report_cache_keys((token,))
        return None
    return data


def cache_shared_run_report(
    token: str,
    *,
    data: dict[str, Any],
    organization_id: Any,
    test_execution_id: Any,
    expires_at: datetime | None,
    now: datetime | None = None,
) -> None:
    """Store serialized public report in Redis with a short bounded TTL."""
    if not token or len(token) > 64:
        return
    ttl_seconds = SHARED_RUN_REPORT_CACHE_TTL_SECONDS
    if expires_at is not None:
        current_time = now or timezone.now()
        remaining = int((expires_at - current_time).total_seconds())
        if remaining <= 0:
            return
        ttl_seconds = min(ttl_seconds, remaining)
    envelope = {
        "data": data,
        "org_id": str(organization_id),
        "execution_id": str(test_execution_id),
        "expires_at": expires_at.isoformat() if expires_at is not None else None,
    }
    try:
        cache.set(shared_run_report_cache_key(token), envelope, timeout=ttl_seconds)
    except Exception:
        logger.warning("shared_run_report_cache_write_failed", exc_info=True)


def resolve_public_run_share_link(
    token: str, *, now: datetime | None = None
) -> SimulationRunShareLink | None:
    """Resolve an active, non-expired share link by opaque token without workspace filtering."""
    if not token or len(token) > 64:
        return None
    current_time = now or timezone.now()
    return cast(
        SimulationRunShareLink | None,
        SimulationRunShareLink.no_workspace_objects.select_related(
            "organization",
            "workspace",
            "test_execution",
            "test_execution__run_test",
            "test_execution__run_test__organization",
            "test_execution__agent_version",
            "test_execution__run_test__agent_version",
            "test_execution__hosted_harness_job",
            "test_execution__hosted_harness_job__environment",
            "test_execution__hosted_harness_job__agent_version",
        )
        .filter(
            token=token,
            is_active=True,
            test_execution__deleted=False,
            test_execution__run_test__deleted=False,
        )
        .filter(Q(expires_at__isnull=True) | Q(expires_at__gt=current_time))
        .first(),
    )


def _display_environment_name(
    execution: TestExecution, job: HostedHarnessJob | None
) -> str:
    if job is not None:
        if job.environment is not None:
            return environment_name(job.environment)
        return environment_name(job)
    run_name = str(getattr(execution.run_test, "name", "") or "").strip()
    if run_name:
        return run_name[:255]
    return f"simulation-{str(execution.id)[:8]}"


def _run_ordinal(execution: TestExecution) -> int:
    count = TestExecution.no_workspace_objects.filter(
        user_runs("hosted_harness_job__"),
        run_test=execution.run_test,
        created_at__lte=execution.created_at,
    ).count()
    return max(int(count), 1)


def _run_versions(
    execution: TestExecution, job: HostedHarnessJob | None
) -> SharedRunVersions:
    pinned = (
        run_version_labels([execution.id], readiness=False).get(str(execution.id)) or {}
    )
    pinned_agent = pinned.get("agent_version")
    pinned_env = pinned.get("environment_version")
    pinned_suite = pinned.get("suite_version")

    agent_label: str | None = None
    if isinstance(pinned_agent, Mapping) and pinned_agent.get("label"):
        agent_label = str(pinned_agent["label"])[:255]
    else:
        agent_version = (
            execution.agent_version
            or execution.run_test.agent_version
            or (job.agent_version if job is not None else None)
        )
        if agent_version is not None:
            version_name = getattr(agent_version, "version_name", None)
            version_number = getattr(agent_version, "version_number", None)
            if version_name:
                agent_label = str(version_name)[:255]
            elif version_number is not None:
                agent_label = f"v{version_number}"

    environment_label = (
        str(pinned_env["label"])[:255]
        if isinstance(pinned_env, Mapping) and pinned_env.get("label")
        else None
    )
    suite_label = (
        str(pinned_suite["label"])[:255]
        if isinstance(pinned_suite, Mapping) and pinned_suite.get("label")
        else None
    )
    return SharedRunVersions(
        agent_label=agent_label,
        environment_label=environment_label,
        suite_label=suite_label,
    )


def _must_pass_scenario_keys(job: HostedHarnessJob | None) -> set[str]:
    if job is None or not job.suite_version_id:
        return set()
    return {
        key
        for key, content in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=job.suite_version_id
        ).values_list("scenario_key", "content")
        if isinstance(content, Mapping) and content.get("must_pass") is True
    }


def _non_negative_int(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)) and math.isfinite(float(value)) and value >= 0:
        return int(value)
    return None


def _extract_persona_label(
    shared_persona: Any, source_scenario: HostedHarnessScenario | None
) -> str | None:
    if shared_persona:
        return str(shared_persona)[:255]
    raw_persona = source_scenario.persona if source_scenario is not None else None
    if isinstance(raw_persona, str) and raw_persona.strip():
        return raw_persona.strip()[:255]
    if isinstance(raw_persona, Mapping):
        for field_name in ("name", "persona", "label", "title"):
            candidate = raw_persona.get(field_name)
            if candidate:
                return str(candidate).strip()[:255] or None
    return None


def _safe_ended_reason(
    *,
    code: str,
    domain: str,
    not_started: bool = False,
) -> SharedTrialEndedReason:
    normalized_domain = str(domain or "").strip().lower()
    if normalized_domain not in _HARNESS_FAILURE_DOMAIN_SET:
        normalized_domain = "infrastructure"

    candidate_code = str(code or "").strip().lower()
    if candidate_code in _ALLOWED_PUBLIC_FAILURE_CODES:
        public_code = candidate_code
        if public_code == "user_canceled" and not_started:
            text = "Didn't start — run was stopped."
        else:
            text = _ENDED_REASON_TEXT_BY_CODE[public_code]
    else:
        public_code = "not_started" if not_started else "unknown_failure"
        text = (
            _ENDED_REASON_TEXT_BY_CODE["not_started"]
            if not_started
            else _ENDED_REASON_TEXT_BY_DOMAIN.get(
                normalized_domain, "Interrupted before the trial finished."
            )
        )
    return SharedTrialEndedReason(
        code=public_code,
        domain=normalized_domain,
        text=text[:500],
    )


def _derive_trial_outcome(
    *,
    call: CallExecution,
    outcome: str,
    receipt_body: Mapping[str, Any],
    job: HostedHarnessJob | None,
    eval_configs: dict[str, SimulateEvalConfig] | None = None,
    eval_specs: dict[str, Any] | None = None,
) -> tuple[LiveTrialState, LiveTrialVerdict | None, SharedTrialEndedReason | None]:
    receipt_failure = (
        receipt_body.get("failure")
        if isinstance(receipt_body.get("failure"), Mapping)
        else None
    )
    receipt_call = (
        receipt_body.get("call")
        if isinstance(receipt_body.get("call"), Mapping)
        else None
    )
    started_in_receipt = bool(receipt_call and receipt_call.get("started_at"))
    call_started = call.started_at is not None or started_in_receipt

    receipt_failure_domain = (
        str(receipt_failure.get("domain") or "").strip().lower()
        if receipt_failure is not None
        else ""
    )
    if (
        receipt_failure is not None
        and outcome == "error"
        and receipt_failure_domain in _INTERRUPTED_FAILURE_DOMAINS
    ):
        state = (
            LiveTrialState.INTERRUPTED if call_started else LiveTrialState.NOT_STARTED
        )
        return (
            state,
            None,
            _safe_ended_reason(
                code=str(receipt_failure.get("code") or state.value),
                domain=receipt_failure_domain,
                not_started=(state == LiveTrialState.NOT_STARTED),
            ),
        )

    if call.status == CallExecution.CallStatus.COMPLETED:
        if outcome == "passed":
            return LiveTrialState.DONE, LiveTrialVerdict.PASSED, None
        if outcome == "failed":
            failed_reason = (
                _safe_ended_reason(
                    code=str(receipt_failure.get("code") or "agent_failed"),
                    domain=str(receipt_failure.get("domain") or "agent"),
                )
                if receipt_failure is not None
                else None
            )
            return LiveTrialState.DONE, LiveTrialVerdict.FAILED, failed_reason
        call_meta = (
            call.call_metadata if isinstance(call.call_metadata, Mapping) else {}
        )
        meta_receipt = call_meta.get("hosted_harness_receipt")
        receipt_status = (
            str(
                receipt_body.get("status")
                or (
                    meta_receipt.get("status")
                    if isinstance(meta_receipt, Mapping)
                    else ""
                )
                or ""
            )
            .strip()
            .lower()
        )
        harness_outcome = (
            str(call_meta.get("harness_outcome_status") or "").strip().lower()
        )
        verdict = _resolve_scored_receipt_verdict(
            receipt_status=receipt_status,
            harness_outcome=harness_outcome,
            failure_domain=receipt_failure_domain,
            call_execution=cast(Any, call),
            eval_configs=eval_configs or {},
            eval_specs=eval_specs if eval_specs is not None else {},
        )
        if verdict == LiveTrialVerdict.PASSED:
            return LiveTrialState.DONE, LiveTrialVerdict.PASSED, None
        if verdict == LiveTrialVerdict.FAILED:
            failed_reason = (
                _safe_ended_reason(
                    code=str(receipt_failure.get("code") or "agent_failed"),
                    domain=str(receipt_failure.get("domain") or "agent"),
                )
                if receipt_failure is not None
                else None
            )
            return LiveTrialState.DONE, LiveTrialVerdict.FAILED, failed_reason
        unmeasured_reason = (
            _safe_ended_reason(
                code=str(receipt_failure.get("code") or outcome),
                domain=str(receipt_failure.get("domain") or "grading"),
            )
            if receipt_failure is not None
            else None
        )
        return LiveTrialState.DONE, LiveTrialVerdict.UNMEASURED, unmeasured_reason

    if outcome == "failed":
        ended = _safe_ended_reason(
            code=str((receipt_failure or {}).get("code") or "agent_failed"),
            domain=str((receipt_failure or {}).get("domain") or "agent"),
        )
        return LiveTrialState.DONE, LiveTrialVerdict.FAILED, ended

    state = LiveTrialState.INTERRUPTED if call_started else LiveTrialState.NOT_STARTED
    if receipt_failure is not None:
        ended = _safe_ended_reason(
            code=str(receipt_failure.get("code") or state.value),
            domain=str(receipt_failure.get("domain") or "infrastructure"),
            not_started=(state == LiveTrialState.NOT_STARTED),
        )
        return state, None, ended

    if call.status == CallExecution.CallStatus.CANCELLED or (
        job is not None
        and (
            job.state == HostedHarnessJob.State.CANCELED
            or job.cancel_requested_at is not None
        )
    ):
        ended = _safe_ended_reason(
            code="user_canceled",
            domain="infrastructure",
            not_started=(state == LiveTrialState.NOT_STARTED),
        )
        return state, None, ended

    job_failure = (
        job.failure if job is not None and isinstance(job.failure, Mapping) else None
    )
    if job_failure is not None:
        ended = _safe_ended_reason(
            code=str(job_failure.get("code") or state.value),
            domain=str(job_failure.get("domain") or "infrastructure"),
            not_started=(state == LiveTrialState.NOT_STARTED),
        )
        return state, None, ended

    ended = _safe_ended_reason(
        code="trial_interrupted"
        if state == LiveTrialState.INTERRUPTED
        else "not_started",
        domain="infrastructure",
        not_started=(state == LiveTrialState.NOT_STARTED),
    )
    return state, None, ended


def _parse_receipt_timestamp(raw: Any) -> datetime | None:
    if not isinstance(raw, str) or not raw.strip():
        return None
    parsed = parse_datetime(raw.strip())
    if not isinstance(parsed, datetime) or timezone.is_naive(parsed):
        return None
    return parsed


def _resolve_trial_duration_ms(
    *,
    call: CallExecution,
    receipt_body: Mapping[str, Any],
    started_at: datetime | None,
    ended_at: datetime | None,
) -> int | None:
    receipt_call = receipt_body.get("call")
    if isinstance(receipt_call, Mapping):
        receipt_duration_ms = _non_negative_int(receipt_call.get("duration_ms"))
        if receipt_duration_ms is not None:
            return receipt_duration_ms
    raw_duration_seconds = getattr(call, "duration_seconds", None)
    if (
        isinstance(raw_duration_seconds, (int, float))
        and not isinstance(raw_duration_seconds, bool)
        and math.isfinite(float(raw_duration_seconds))
        and float(raw_duration_seconds) > 0
    ):
        return round(float(raw_duration_seconds) * 1000)
    if started_at is not None and ended_at is not None:
        delta_ms = max(0, round((ended_at - started_at).total_seconds() * 1000))
        if delta_ms > 0:
            return delta_ms
    if (
        isinstance(raw_duration_seconds, (int, float))
        and not isinstance(raw_duration_seconds, bool)
        and raw_duration_seconds == 0
        and (call.ended_at is not None or call.completed_at is not None)
    ):
        return 0
    if started_at is not None and ended_at is not None:
        return 0
    return None


def _build_shared_report_in_context(
    link: SimulationRunShareLink,
    execution: TestExecution,
    job: HostedHarnessJob | None,
    run_status: LiveRunStatus,
) -> SharedRunReportData:
    calls = list(
        CallExecution.no_workspace_objects.filter(test_execution=execution)
        .select_related("scenario")
        .order_by("created_at", "id")
    )
    call_ids = [call.id for call in calls]

    executions_by_call_id: dict[uuid.UUID, HostedHarnessExecution] = {}
    if call_ids:
        for allocated_execution in HostedHarnessExecution.no_workspace_objects.filter(
            call_execution_id__in=call_ids
        ).select_related("source_scenario"):
            executions_by_call_id[allocated_execution.call_execution_id] = (
                allocated_execution
            )

    receipts_by_execution_id: dict[uuid.UUID, HostedHarnessReceipt] = {}
    if job is not None and executions_by_call_id:
        execution_ids = [row.id for row in executions_by_call_id.values()]
        for receipt in HostedHarnessReceipt.no_workspace_objects.filter(
            current_receipt_filter(job),
            execution_id__in=execution_ids,
        ).only("execution_id", "status", "body"):
            if receipt.execution_id is not None:
                receipts_by_execution_id[receipt.execution_id] = receipt

    eval_config_ids: list[uuid.UUID] = []
    seen_eval_ids: set[str] = set()
    for call in calls:
        if not isinstance(call.eval_outputs, Mapping):
            continue
        for raw_eval_id in call.eval_outputs:
            eval_id_str = str(raw_eval_id)
            if eval_id_str in seen_eval_ids:
                continue
            seen_eval_ids.add(eval_id_str)
            try:
                eval_config_ids.append(uuid.UUID(eval_id_str))
            except (ValueError, TypeError):
                continue

    live_eval_configs: dict[str, SimulateEvalConfig] = (
        {
            str(config.id): config
            for config in SimulateEvalConfig.no_workspace_objects.filter(
                id__in=eval_config_ids
            ).select_related("eval_template")
        }
        if eval_config_ids
        else {}
    )

    harness_scenarios, dimensions = call_scenario_sources(calls)
    must_pass_keys = _must_pass_scenario_keys(job)
    pinned_docs = _pinned_scenario_docs(job) if job is not None else {}

    initial_turn_counts: dict[uuid.UUID, int] = {}
    missing_turn_call_ids: list[uuid.UUID] = []
    voice_missing_turn_call_ids: set[uuid.UUID] = set()
    receipt_bodies_by_call: dict[uuid.UUID, Mapping[str, Any]] = {}

    for call in calls:
        metadata = call.call_metadata if isinstance(call.call_metadata, Mapping) else {}
        harness_execution = executions_by_call_id.get(call.id)
        receipt_row = (
            receipts_by_execution_id.get(harness_execution.id)
            if harness_execution is not None
            else None
        )
        raw_receipt = (
            receipt_row.body
            if receipt_row is not None and isinstance(receipt_row.body, Mapping)
            else metadata.get("hosted_harness_receipt")
        )
        receipt_body = raw_receipt if isinstance(raw_receipt, Mapping) else {}
        receipt_bodies_by_call[call.id] = receipt_body

        metrics = (
            call.conversation_metrics_data
            if isinstance(call.conversation_metrics_data, Mapping)
            else None
        )
        raw_receipt_call = receipt_body.get("call")
        receipt_call = (
            raw_receipt_call if isinstance(raw_receipt_call, Mapping) else None
        )
        turns = resolve_call_turn_count(metrics, receipt_call)
        if turns is not None:
            initial_turn_counts[call.id] = turns
        else:
            missing_turn_call_ids.append(call.id)
            if call.simulation_call_type == CallExecution.SimulationCallType.VOICE:
                voice_missing_turn_call_ids.add(call.id)

    fallback_turns = fallback_transcript_turn_counts(
        missing_turn_call_ids,
        voice_call_ids=voice_missing_turn_call_ids,
    )

    counts = SharedRunCounts(
        total=0,
        queued=0,
        running=0,
        grading=0,
        done=0,
        passed=0,
        failed=0,
        not_scored=0,
        interrupted=0,
        not_started=0,
    )
    critical = SharedRunCriticalCounts(total=0, passed=0, failed=0)
    sortable_trials: list[tuple[tuple[Any, ...], SharedTrialRow]] = []
    eval_specs: dict[str, Any] = {}

    for call in calls:
        metadata = call.call_metadata if isinstance(call.call_metadata, Mapping) else {}
        harness_execution = executions_by_call_id.get(call.id)
        source_scenario = (
            harness_execution.source_scenario
            if harness_execution is not None
            else harness_scenarios.get(str(call.id))
        )
        receipt_body = receipt_bodies_by_call[call.id]
        shared_columns = row_level_columns(call, harness_scenarios, dimensions)
        outcome = call_outcome(call, live_eval_configs, eval_specs)

        state, verdict, ended_reason = _derive_trial_outcome(
            call=call,
            outcome=outcome,
            receipt_body=receipt_body,
            job=job,
            eval_configs=live_eval_configs,
            eval_specs=eval_specs,
        )

        scenario_key = (
            harness_execution.execution_key
            if harness_execution is not None
            else str(
                metadata.get("harness_scenario_key")
                or receipt_body.get("scenario_key")
                or call.id
            )
        )[:255]
        authored_key = (
            source_scenario.scenario_key
            if source_scenario is not None
            else str(metadata.get("harness_scenario_key") or "")
        )
        suite_doc = pinned_docs.get(authored_key) or pinned_docs.get(scenario_key)
        scenario_name = resolve_call_scenario_name(
            source_scenario_name=(
                source_scenario.name if source_scenario is not None else None
            ),
            call_scenario_name=call.scenario.name
            if call.scenario is not None
            else None,
            call_scenario_type=(
                call.scenario.scenario_type if call.scenario is not None else None
            ),
            call_scenario_dataset_id=(
                call.scenario.dataset_id if call.scenario is not None else None
            ),
            has_harness_source=source_scenario is not None or suite_doc is not None,
            scenario_key=scenario_key,
            suite_doc=suite_doc,
            scenario_metadata=(
                call.scenario.metadata
                if call.scenario is not None
                and isinstance(call.scenario.metadata, Mapping)
                else None
            ),
            call_metadata=metadata,
            allow_description_fallback=False,
        )
        scenario_id = (
            str(source_scenario.id)
            if source_scenario is not None
            else (str(call.scenario_id) if call.scenario_id else None)
        )
        trial_index = (
            max(int(harness_execution.trial_index), 1)
            if harness_execution is not None
            else max(_non_negative_int(metadata.get("harness_trial_index")) or 1, 1)
        )
        scenario_meta = (
            call.scenario.metadata
            if call.scenario is not None and isinstance(call.scenario.metadata, Mapping)
            else {}
        )
        is_critical = bool(
            (authored_key and authored_key in must_pass_keys)
            or (scenario_key in must_pass_keys)
            or metadata.get("must_pass") is True
            or metadata.get("critical") is True
            or scenario_meta.get("must_pass") is True
        )
        turn_count = initial_turn_counts.get(call.id, fallback_turns.get(call.id, 0))

        counts["total"] += 1
        if state == LiveTrialState.DONE:
            counts["done"] += 1
            if verdict == LiveTrialVerdict.PASSED:
                counts["passed"] += 1
            elif verdict == LiveTrialVerdict.FAILED:
                counts["failed"] += 1
            else:
                counts["not_scored"] += 1
        elif state == LiveTrialState.INTERRUPTED:
            counts["interrupted"] += 1
        elif state == LiveTrialState.NOT_STARTED:
            counts["not_started"] += 1
        elif state == LiveTrialState.GRADING:
            counts["grading"] += 1
        elif state == LiveTrialState.RUNNING:
            counts["running"] += 1
        else:
            counts["queued"] += 1

        if is_critical:
            critical["total"] += 1
            if state == LiveTrialState.DONE and verdict == LiveTrialVerdict.PASSED:
                critical["passed"] += 1
            elif state == LiveTrialState.DONE and verdict == LiveTrialVerdict.FAILED:
                critical["failed"] += 1

        receipt_call = receipt_body.get("call")
        receipt_call_map = receipt_call if isinstance(receipt_call, Mapping) else {}
        trial_started_at = call.started_at or _parse_receipt_timestamp(
            receipt_call_map.get("started_at")
        )
        trial_ended_at = (
            call.ended_at
            or call.completed_at
            or _parse_receipt_timestamp(receipt_call_map.get("ended_at"))
        )
        trial_duration_ms = _resolve_trial_duration_ms(
            call=call,
            receipt_body=receipt_body,
            started_at=trial_started_at,
            ended_at=trial_ended_at,
        )
        row = SharedTrialRow(
            call_execution_id=str(call.id),
            scenario_id=scenario_id,
            scenario_key=scenario_key,
            scenario_name=scenario_name,
            persona_label=_extract_persona_label(
                shared_columns.get("persona"), source_scenario
            ),
            trial_index=trial_index,
            critical=is_critical,
            state=state.value,
            verdict=verdict.value if verdict is not None else None,
            ended_reason=ended_reason,
            started_at=trial_started_at,
            ended_at=trial_ended_at,
            duration_ms=trial_duration_ms,
            turn_count=turn_count,
        )
        sort_key = (
            source_scenario.number
            if source_scenario is not None and source_scenario.number is not None
            else 10**9,
            scenario_key,
            trial_index,
            call.created_at,
            str(call.id),
        )
        sortable_trials.append((sort_key, row))

    sortable_trials.sort(key=lambda item: item[0])
    stops: list[RunStop] = stop_history(job) if job is not None else []

    return SharedRunReportData(
        test_execution_id=str(execution.id),
        environment_name=_display_environment_name(execution, job),
        ordinal=_run_ordinal(execution),
        status=run_status.value,
        started_at=execution.started_at,
        ended_at=execution.completed_at
        or (job.terminal_at if job is not None else None),
        versions=_run_versions(execution, job),
        counts=counts,
        critical=critical,
        stops=stops,
        trials=[row for _, row in sortable_trials],
        shared_at=link.created_at,
        expires_at=link.expires_at,
    )


def build_shared_run_report(
    link: SimulationRunShareLink,
) -> SharedRunReportData | None:
    """Build the strictly allow-listed public read-only report for a finished shared run."""
    execution = link.test_execution
    if execution.deleted or execution.run_test.deleted:
        return None

    job = hosted_job_for_execution(execution)
    run_status = derive_run_status(execution, job)
    if run_status not in TERMINAL_LIVE_RUN_STATUSES:
        return None

    previous_workspace = get_current_workspace()
    previous_organization = get_current_organization()
    previous_user = get_current_user()
    set_workspace_context(workspace=link.workspace, organization=link.organization)
    try:
        return _build_shared_report_in_context(link, execution, job, run_status)
    finally:
        set_workspace_context(
            workspace=previous_workspace,
            organization=previous_organization,
            user=previous_user,
        )


__all__ = [
    "SharedRunCounts",
    "SharedRunCriticalCounts",
    "SharedRunReportData",
    "SharedRunVersions",
    "SharedTrialEndedReason",
    "SharedTrialRow",
    "build_shared_run_report",
    "derive_run_status",
    "get_active_run_share_link",
    "hosted_job_for_execution",
    "is_run_terminal",
    "resolve_public_run_share_link",
    "scoped_test_execution_for_share",
]

"""Sandbox-free change verification: run a user-selected agent version (code or hosted)
against a finished baseline run's failing, held-back, and must-pass scenarios."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any
from uuid import UUID

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    AgentVersion,
    HarnessAgentVersionRuntime,
    HostedHarnessJob,
    TestExecution,
)
from simulate.pydantic_schemas.agent_fix import (
    OUTSIDE_ATTEMPTS_MAX,
    OUTSIDE_SUMMARY_MAX,
    SCENARIOS_MAX,
    CandidateOutcome,
    CandidateVerdict,
    FixRequest,
    FixStep,
    LaunchScenario,
    Surface,
    VerdictTier,
    VerifyChangeSpec,
)
from simulate.selectors.agent_fix import (
    DEFAULT_BUDGET_CREDITS,
    FINISHED_RUN_STATES,
    active_fix_blocker,
    default_max_minutes,
    scenario_results,
)
from simulate.selectors.agent_fix_outside import attempts_used
from simulate.selectors.agent_fix_verify import (
    compute_verify_split,
    used_verify_runs,
    verify_mode_runs,
)
from simulate.selectors.evidence_import import evidence_origins
from simulate.services.agent_fix_runs import close_fix_run
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
)
from simulate.temporal.client import (
    start_agent_fix_verify_workflow,
    start_hosted_harness_gateway_workflow,
)

logger = structlog.get_logger(__name__)

VERIFY_CHECK_LABEL = "verify-candidate"


def _version_already_checked(
    counted: Sequence[AgentFixRun], candidate_version_id: UUID
) -> bool:
    for run in counted:
        for candidate in run.candidates.all():
            if (
                candidate.agent_version_id == candidate_version_id
                and candidate.verdict is not None
            ):
                return True
    return False


def start_verify_change(
    source_run: HostedHarnessJob,
    *,
    agent_version_id: UUID,
    summary: str = "",
    user: Any,
) -> AgentFixRun:
    """Start a sandbox-free verification of ``agent_version_id`` against ``source_run``.

    Works for both code agents (GitHub/archive) and hosted agents (Vapi/Retell/endpoint).
    Billed as a simulation check run with no LLM proposer calls. Held-back cases are
    always computed deterministically and never zeroed for browser sessions.
    """
    environment = source_run.environment
    if environment is None or environment.deleted:
        raise HostedHarnessError(
            "fix_source_not_a_run",
            "Verify a change starts from a finished run.",
            status_code=422,
        )
    if environment.state != HostedHarnessJob.State.COMPLETED:
        raise HostedHarnessError(
            "environment_not_ready",
            "This environment must finish building before you can verify a change.",
            status_code=409,
        )
    if source_run.state not in FINISHED_RUN_STATES:
        raise HostedHarnessError(
            "fix_source_running",
            "This run is still going. Verify a change once it finishes.",
            status_code=409,
        )
    base_version_id = source_run.agent_version_id or environment.agent_version_id
    base_version = (
        AgentVersion.no_workspace_objects.filter(id=base_version_id).first()
        if base_version_id is not None
        else None
    )
    if base_version is None:
        raise HostedHarnessError(
            "environment_agent_unversioned",
            "This baseline run has no saved agent version to compare against.",
            status_code=422,
        )
    candidate_version = (
        AgentVersion.no_workspace_objects.filter(
            Q(workspace_id=environment.workspace_id) | Q(workspace__isnull=True),
            id=agent_version_id,
            agent_definition_id=base_version.agent_definition_id,
            organization_id=environment.organization_id,
            deleted=False,
        )
        .exclude(
            harness_runtime__preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED
        )
        .first()
    )
    if candidate_version is None:
        raise HostedHarnessError(
            "fix_verify_version_not_found",
            "Selected agent version does not belong to this environment's agent.",
            status_code=404,
        )
    if candidate_version.id == base_version.id:
        raise HostedHarnessError(
            "fix_verify_same_version",
            "Pick a different agent version than the baseline run's version.",
            status_code=422,
        )
    if blocked := active_fix_blocker(environment):
        raise blocked
    counted = used_verify_runs(source_run)
    if refused := attempts_used(len(counted)):
        raise refused
    if _version_already_checked(counted, candidate_version.id):
        raise HostedHarnessError(
            "fix_verify_version_checked",
            f"Version v{candidate_version.version_number} was already checked against"
            " this baseline run.",
            status_code=409,
        )
    split = compute_verify_split(source_run)
    if not split.target_keys:
        raise HostedHarnessError(
            "fix_verify_no_scenarios",
            "This baseline run has no scenarios to verify against.",
            status_code=422,
        )
    target_keys = split.target_keys[:SCENARIOS_MAX]
    target_set = set(target_keys)
    held_back = [key for key in split.held_back_keys if key in target_set]
    protected_keys = split.protected_keys[:SCENARIOS_MAX]
    cap = int(getattr(settings, "HARNESS_MAX_EXECUTIONS_PER_RUN", 200))
    all_keys = list(dict.fromkeys([*held_back, *target_keys, *protected_keys]))
    if len(all_keys) > cap:
        raise HostedHarnessError(
            "fix_verify_too_many_scenarios",
            f"This baseline run has {len(all_keys)} scenarios to check, above the"
            f" {cap}-scenario limit.",
            status_code=422,
        )
    clean_summary = (summary or "").strip()[:OUTSIDE_SUMMARY_MAX]
    # Outside the transaction: usage check may contact the billing service.
    require_harness_call_usage(environment)
    with transaction.atomic():
        advisory_xact_lock(f"agent-fix-verify:{environment.id}")
        if blocked := active_fix_blocker(environment):
            raise blocked
        previous_runs = list(verify_mode_runs(source_run))
        counted = used_verify_runs(source_run)
        if refused := attempts_used(len(counted)):
            raise refused
        if _version_already_checked(counted, candidate_version.id):
            raise HostedHarnessError(
                "fix_verify_version_checked",
                f"Version v{candidate_version.version_number} was already checked"
                " against this baseline run.",
                status_code=409,
            )
        previous = previous_runs[-1] if previous_runs else None
        attempt_number = len(counted) + 1
        fix_request = FixRequest(
            target_scenario_keys=target_keys,
            protected_scenario_keys=protected_keys,
            held_back_scenario_keys=held_back,
            locked_version_id=split.locked_version_id,
            failing_sub_goals=split.failing_sub_goals,
            surfaces=[Surface.PROMPT],
            locked_paths=[],
            budget_usd=DEFAULT_BUDGET_CREDITS / 100,
            max_minutes=default_max_minutes(split.total_count),
            evidence=evidence_origins(environment, target_keys),
            verify_change=VerifyChangeSpec(
                candidate_agent_version_id=candidate_version.id,
                candidate_version_number=candidate_version.version_number,
                summary=clean_summary,
                number=attempt_number,
            ),
        )
        plan = {
            "target": max(0, len(target_keys) - len(held_back)),
            "held_back": len(held_back),
            "must_pass": len(protected_keys),
            "protected": len(protected_keys),
            "max_candidates": OUTSIDE_ATTEMPTS_MAX,
            "repeats": 1,
            "baseline_spread_pts": 0,
        }
        try:
            fix_run = AgentFixRun.no_workspace_objects.create(
                organization_id=environment.organization_id,
                workspace_id=environment.workspace_id,
                environment=environment,
                source_run=source_run,
                base_agent_version_id=base_version.id,
                suite_version_id=source_run.suite_version_id,
                attempt_of=previous,
                created_by=user,
                state=AgentFixRun.State.RUNNING,
                stage="verify",
                step=FixStep.VERIFY.value,
                plan=plan,
                request=fix_request.model_dump(mode="json"),
                started_at=timezone.now(),
            )
        except IntegrityError as exc:
            if "uniq_active_agent_fix_per_environment" not in str(exc):
                raise
            raise HostedHarnessError(
                "fix_run_active",
                "this environment already has an epoch in progress",
                status_code=409,
            ) from exc
        AgentFixCandidate.no_workspace_objects.create(
            fix_run=fix_run,
            attempt=1,
            agent_version=candidate_version,
            patch_object_key="",
            summary=clean_summary
            or f"Your change in v{candidate_version.version_number}",
            outcome=CandidateOutcome.PENDING.value,
        )
        fix_run_id = str(fix_run.id)
        transaction.on_commit(lambda: _start_verify_workflow(fix_run_id))
    logger.info(
        "agent_fix_verify_started",
        fix_run=str(fix_run.id),
        environment=str(environment.id),
        candidate_version=str(candidate_version.id),
        attempt=attempt_number,
    )
    fix_run.refresh_from_db()
    return fix_run


def _start_verify_workflow(fix_run_id: str) -> None:
    try:
        start_agent_fix_verify_workflow(fix_run_id)
    except Exception:
        logger.exception("agent_fix_verify_workflow_start_failed", fix_run=fix_run_id)
        close_fix_run(
            fix_run_id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_dispatch_failed",
                "message": "the verification could not be scheduled; try again",
            },
        )


def _pass_rate(
    keys: Sequence[str], results_by_key: Mapping[str, LaunchScenario]
) -> tuple[int, int, float]:
    judged = [
        results_by_key[key]
        for key in keys
        if key in results_by_key and results_by_key[key].passed is not None
    ]
    if not judged:
        return 0, 0, 0.0
    passed = sum(1 for item in judged if item.passed is True)
    return passed, len(judged), passed / len(judged)


def advance_verify_change(fix_run_id: str) -> bool:
    """Advance a sandbox-free verification run by one tick.

    Creates and dispatches the candidate check run if absent, polls while running,
    enforces the time deadline, and computes the verdict once finished.
    Returns True when the run is terminal and needs no more ticks.
    """
    fix_run = (
        AgentFixRun.no_workspace_objects.select_related(
            "environment", "source_run", "base_agent_version"
        )
        .prefetch_related("candidates__agent_version")
        .filter(id=fix_run_id)
        .first()
    )
    if fix_run is None or fix_run.state not in AgentFixRun.ACTIVE_STATES:
        return True
    if fix_run.state == AgentFixRun.State.STOPPING:
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        return True
    source_run = fix_run.source_run
    if source_run is None or source_run.deleted:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_source_deleted",
                "message": "the baseline run was deleted",
            },
        )
        return True
    req = FixRequest.model_validate(fix_run.request)
    spec = req.verify_change
    if spec is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_verify_invalid",
                "message": "verification request is missing its version",
            },
        )
        return True

    check_run = (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run, agent_version_id=spec.candidate_agent_version_id
        )
        .order_by("-created_at")
        .first()
    )
    if check_run is None:
        cap = int(getattr(settings, "HARNESS_MAX_EXECUTIONS_PER_RUN", 200))
        all_keys = list(
            dict.fromkeys(
                [
                    *req.held_back_scenario_keys,
                    *req.target_scenario_keys,
                    *req.protected_scenario_keys,
                ]
            )
        )
        if len(all_keys) > cap:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_verify_too_many_scenarios",
                    "message": (
                        f"This verification needs {len(all_keys)} scenarios, above"
                        f" the {cap}-scenario limit."
                    ),
                },
            )
            return True
        try:
            check_run, _created = create_selected_harness_run(
                fix_run.environment,
                scenario_keys=all_keys,
                trials=1,
                idempotency_key=f"verify-change:{fix_run.id}",
                picks=VersionPicks(
                    agent_version_id=spec.candidate_agent_version_id,
                    environment_version_id=source_run.environment_version_id,
                    suite_version_id=fix_run.suite_version_id
                    or source_run.suite_version_id,
                ),
                fix_run=fix_run,
                for_agent_fix=True,
            )
        except HostedHarnessError as exc:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={"code": exc.code, "message": exc.message},
            )
            return True
        if check_run.fix_label != VERIFY_CHECK_LABEL:
            HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
                fix_label=VERIFY_CHECK_LABEL
            )
            check_run.fix_label = VERIFY_CHECK_LABEL
        if check_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(check_run)
        return False

    if check_run.fix_label != VERIFY_CHECK_LABEL:
        HostedHarnessJob.no_workspace_objects.filter(id=check_run.id).update(
            fix_label=VERIFY_CHECK_LABEL
        )
        check_run.fix_label = VERIFY_CHECK_LABEL

    if check_run.state not in FINISHED_RUN_STATES:
        deadline = (fix_run.started_at or fix_run.created_at) + timedelta(
            minutes=req.max_minutes
        )
        if timezone.now() >= deadline:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_verify_timeout",
                    "message": f"verification took over {req.max_minutes} minutes",
                },
            )
            return True
        # Re-dispatch if still QUEUED (idempotent via Temporal USE_EXISTING) so a crash
        # between create_selected_harness_run and dispatch never strands the check run.
        if check_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(check_run)
        return False

    if check_run.state == HostedHarnessJob.State.CANCELED:
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        return True
    if check_run.state != HostedHarnessJob.State.COMPLETED:
        failure = check_run.failure if isinstance(check_run.failure, Mapping) else {}
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": str(failure.get("code") or "fix_verify_check_failed"),
                "message": str(
                    failure.get("message")
                    or "The verification check run did not finish."
                ),
            },
        )
        return True

    return _score_and_finish(fix_run, source_run, check_run, req)


def _score_and_finish(
    fix_run: AgentFixRun,
    source_run: HostedHarnessJob,
    check_run: HostedHarnessJob,
    req: FixRequest,
) -> bool:
    candidate = next(iter(fix_run.candidates.all()), None)
    if candidate is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_verify_no_candidate",
                "message": "verification has no candidate to score",
            },
        )
        return True

    base_by_key = {row.key: row for row in scenario_results(source_run)}
    cand_by_key = {row.key: row for row in scenario_results(check_run)}
    if not any(row.passed is not None for row in cand_by_key.values()):
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_verify_unjudged",
                "message": "No scenarios in the verification run were judged.",
            },
        )
        return True

    held_keys = [
        key
        for key in req.held_back_scenario_keys
        if key in cand_by_key or key in base_by_key
    ]
    held_set = set(held_keys)
    target_keys = [key for key in req.target_scenario_keys if key not in held_set]
    target_eval_keys = target_keys or list(req.target_scenario_keys)

    base_t_pass, base_t_n, base_target_rate = _pass_rate(target_eval_keys, base_by_key)
    cand_t_pass, cand_t_n, cand_target_rate = _pass_rate(target_eval_keys, cand_by_key)
    target_pass_rate = (round(base_target_rate, 4), round(cand_target_rate, 4))

    held_back_pass_rate: tuple[float, float] | None = None
    held_unjudged = False
    base_h_pass = base_h_n = cand_h_pass = cand_h_n = 0
    base_held_rate = cand_held_rate = 0.0
    if held_keys:
        base_h_pass, base_h_n, base_held_rate = _pass_rate(held_keys, base_by_key)
        cand_h_pass, cand_h_n, cand_held_rate = _pass_rate(held_keys, cand_by_key)
        if cand_h_n > 0:
            held_back_pass_rate = (round(base_held_rate, 4), round(cand_held_rate, 4))
        else:
            held_unjudged = True

    must_pass_regressions: list[str] = []
    for key in req.protected_scenario_keys:
        base_row = base_by_key.get(key)
        cand_row = cand_by_key.get(key)
        if base_row is not None and base_row.passed is True:
            if cand_row is None or cand_row.passed is None:
                must_pass_regressions.append(f"{key}: unjudged")
            elif cand_row.passed is False:
                if cand_row.failing_sub_goals:
                    for sub_goal in cand_row.failing_sub_goals:
                        must_pass_regressions.append(f"{key}: {sub_goal}")
                else:
                    must_pass_regressions.append(f"{key}: failed")

    target_ok = (
        cand_t_n > 0
        and cand_target_rate >= base_target_rate
        and (cand_target_rate > base_target_rate if base_target_rate < 1.0 else True)
    )
    held_ok = (
        False
        if held_unjudged
        else (
            cand_held_rate >= base_held_rate
            if held_back_pass_rate is not None
            else True
        )
    )
    must_pass_ok = not must_pass_regressions
    accepted = must_pass_ok and held_ok and target_ok

    tiers: list[VerdictTier] = [
        VerdictTier(
            name="target",
            status="passed" if target_ok else "failed",
            detail=f"{cand_t_pass}/{cand_t_n} passed (baseline {base_t_pass}/{base_t_n})",
        ),
    ]
    if held_keys:
        tiers.append(
            VerdictTier(
                name="held-back",
                status="passed" if held_ok else "failed",
                detail=(
                    f"0/{len(held_keys)} judged"
                    if held_unjudged
                    else f"{cand_h_pass}/{cand_h_n} passed (baseline {base_h_pass}/{base_h_n})"
                ),
            )
        )
    tiers.append(
        VerdictTier(
            name="must-pass",
            status="passed" if must_pass_ok else "failed",
            detail=(
                "0 regressions"
                if must_pass_ok
                else f"{len(must_pass_regressions)} regression(s)"
            ),
        )
    )

    if accepted:
        reason = "Improved or held target and held-back pass rates with zero must-pass regressions."
    else:
        reasons = []
        if not target_ok:
            reasons.append(
                "target scenarios were not judged"
                if cand_t_n == 0
                else "target pass rate did not improve"
            )
        if not held_ok:
            reasons.append(
                "held-back scenarios were not judged"
                if held_unjudged
                else "held-back pass rate regressed"
            )
        if not must_pass_ok:
            reasons.append(f"{len(must_pass_regressions)} must-pass regression(s)")
        reason = "; ".join(reasons)

    verdict = CandidateVerdict(
        accepted=accepted,
        reason=reason,
        target_pass_rate=target_pass_rate,
        held_back_pass_rate=held_back_pass_rate,
        must_pass_regressions=must_pass_regressions,
        tiers=tiers,
    )
    version_num = candidate.agent_version.version_number
    summary = (
        f"Verified v{version_num}: target {round(base_target_rate * 100)}% →"
        f" {round(cand_target_rate * 100)}% with no must-pass regressions."
        if accepted
        else f"v{version_num} did not pass verification: {reason}."
    )
    ending = "ready" if accepted else "no_improvement"
    now = timezone.now()
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if locked.state not in AgentFixRun.ACTIVE_STATES:
            return True
        if locked.state == AgentFixRun.State.STOPPING:
            locked.state = AgentFixRun.State.STOPPED
            locked.finished_at = now
            locked.save(update_fields=["state", "finished_at", "updated_at"])
            return True
        candidate.verdict = verdict.model_dump(mode="json")
        candidate.outcome = (
            CandidateOutcome.WINNER.value
            if accepted
            else CandidateOutcome.REJECTED.value
        )
        candidate.save(update_fields=["verdict", "outcome", "updated_at"])
        locked.state = (
            AgentFixRun.State.READY if accepted else AgentFixRun.State.NO_IMPROVEMENT
        )
        locked.stage = "done"
        locked.step = FixStep.DONE.value
        locked.report = {
            "ending": ending,
            "summary": summary,
            "winner_candidate_id": str(candidate.id) if accepted else None,
            "flaky_protected": [],
        }
        locked.finished_at = now
        locked.save(
            update_fields=[
                "state",
                "stage",
                "step",
                "report",
                "finished_at",
                "updated_at",
            ]
        )
        from simulate.selectors.live_epoch import invalidate_live_snapshots_for_fix_run

        invalidate_live_snapshots_for_fix_run(locked.id)
    logger.info(
        "agent_fix_verify_finished",
        fix_run=str(fix_run.id),
        accepted=accepted,
        target_pass_rate=target_pass_rate,
        held_back_pass_rate=held_back_pass_rate,
        regressions=len(must_pass_regressions),
    )
    return True


def _dispatch_check_run(run: HostedHarnessJob) -> None:
    """Start the verification check run's gateway workflow; fail immediately if scheduling fails."""
    retry = run.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(run.id),
            str(settings.HARNESS_PUBLIC_BASE_URL).rstrip("/"),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except Exception:
        logger.exception("agent_fix_verify_dispatch_failed", run=str(run.id))
        _fail_unscheduled(run)


def _fail_unscheduled(run: HostedHarnessJob) -> None:
    message = "the verification check run could not be scheduled"
    now = timezone.now()
    with transaction.atomic():
        marked = HostedHarnessJob.no_workspace_objects.filter(
            id=run.id, state=HostedHarnessJob.State.QUEUED
        ).update(
            state=HostedHarnessJob.State.FAILED,
            current_stage="failed",
            terminal_at=now,
            failure={
                "domain": "infrastructure",
                "stage": "queued",
                "code": "scheduler_unavailable",
                "message": message,
            },
        )
        if marked and run.test_execution_id:
            TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
                status=TestExecution.ExecutionStatus.FAILED,
                completed_at=now,
                error_reason=message,
            )

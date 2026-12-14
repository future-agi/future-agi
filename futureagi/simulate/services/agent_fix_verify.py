"""Sandbox-free change verification: run a user-selected agent version (code or hosted)
against a finished baseline run's failing, held-back, and must-pass scenarios."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
from collections.abc import Mapping, Sequence
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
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
    BUDGET_CREDITS_MAX,
    OUTSIDE_ATTEMPTS_MAX,
    OUTSIDE_SUMMARY_MAX,
    SCENARIOS_MAX,
    CandidateOutcome,
    CandidateVerdict,
    FixRequest,
    FixStep,
    LaunchScenario,
    RecheckSpec,
    Surface,
    VerdictTier,
    VerifyChangeSpec,
)
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    active_fix_blocker,
    agent_moved_on,
    default_max_minutes,
    fix_winner,
    is_outside_attempt,
    recheck_required_keys,
    reusable_recheck_baseline,
    scenario_results,
)
from simulate.selectors.agent_fix_outside import attempts_used
from simulate.selectors.agent_fix_verify import (
    compute_verify_split,
    dominant_unjudged_failure,
    used_verify_runs,
    verify_mode_runs,
)
from simulate.selectors.evidence_import import evidence_origins
from simulate.services.agent_fix_agents import agent_kind
from simulate.services.agent_fix_engine import (
    ArchiveTree,
    archive_tree,
    candidate_patch,
    counted_files,
    store_candidate_patch,
    verified_candidate_patch,
)
from simulate.services.agent_fix_notify import (
    dedupe_notify_user_ids,
    notify_fix_run_completed,
)
from simulate.services.agent_fix_runs import (
    close_fix_run,
    enforce_org_epoch_admission,
)
from simulate.services.agent_reading_sandbox import version_source
from simulate.services.harness_agent_versions import advisory_xact_lock
from simulate.services.harness_evals import runnable_eval_config_ids
from simulate.services.harness_usage import require_harness_call_usage
from simulate.services.hosted_harness import (
    HostedHarnessError,
    VersionPicks,
    create_selected_harness_run,
    max_executions_per_run,
)
from simulate.services.hosted_harness_gateway import acquire_source_archive
from simulate.services.run_reliability_v3 import majority_passed
from simulate.temporal.client import (
    start_agent_fix_verify_workflow,
    start_hosted_harness_gateway_workflow,
)
from simulate.utils.websocket_notifications import schedule_epoch_update

logger = structlog.get_logger(__name__)

VERIFY_CHECK_LABEL = "verify-candidate"
RECHECK_BASELINE_LABEL = "recheck-baseline"
RECHECK_CANDIDATE_LABEL = "recheck-candidate"
# Trials a verification check run makes of each scenario. A scenario counts as passed only
# when it passes in most of its trials, on the baseline run and on the candidate alike.
VERIFY_TRIALS = 3
# Minimum fraction of evaluated target and held-back scenarios that must produce a verdict
# (passed=True/False) before scoring a verification run; below this, simulator/infra
# errors close as FAILED (fix_verify_unjudged) instead of NO_IMPROVEMENT.
MIN_VALID_SHARE = 0.75

_CONFLICT_PATTERNS = (
    re.compile(r"^error:\s+patch failed:\s+(.+?):\d+\s*$"),
    re.compile(
        r"^error:\s+(.+?):\s+(?:patch does not apply|already exists|No such file|does not exist)"
    ),
)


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


def _verify_trials(environment: HostedHarnessJob) -> int:
    """Trials per scenario for a verification check run on ``environment``: a locked public
    benchmark refuses any count but its frozen repeats, so it runs those."""
    from simulate.services.public_benchmarks import (
        benchmark_release_metadata,
        enforce_benchmark_run_repeats,
    )

    if benchmark_release_metadata(environment) is None:
        return VERIFY_TRIALS
    return enforce_benchmark_run_repeats(environment, None)


def _estimated_verify_budget_usd(
    environment: HostedHarnessJob, scenario_count: int, *, runs: int = 1
) -> Decimal:
    """Worst-case simulation and eval budget for a sandbox-free verification run."""
    evals = (
        len(runnable_eval_config_ids(environment.run_test_id))
        if environment.run_test_id is not None
        else 0
    )
    per_execution = Decimal(
        settings.AGENT_FIX_WORST_CASE_USD_PER_EXECUTION
    ) + evals * Decimal(settings.AGENT_FIX_WORST_CASE_USD_PER_EVAL)
    estimated = Decimal(max(1, scenario_count) * max(1, runs)) * per_execution
    max_usd = Decimal(BUDGET_CREDITS_MAX) / Decimal(100)
    return min(max_usd, max(Decimal("0.01"), estimated.quantize(Decimal("0.0001"))))


def start_verify_change(
    source_run: HostedHarnessJob,
    *,
    agent_version_id: UUID,
    summary: str = "",
    user: Any,
    notify_me: bool = False,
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
    if split.flaky_only:
        raise HostedHarnessError(
            "fix_verify_nothing_to_fix",
            "Every failing scenario in this baseline run passed in most of its trials,"
            " so no change can show a fix against it. Pick a run where a scenario"
            " failed most of its trials.",
            status_code=422,
        )
    target_keys = split.target_keys[:SCENARIOS_MAX]
    target_set = set(target_keys)
    held_back = [key for key in split.held_back_keys if key in target_set]
    protected_keys = split.protected_keys[:SCENARIOS_MAX]
    cap = max_executions_per_run()
    trials = _verify_trials(environment)
    all_keys = list(dict.fromkeys([*held_back, *target_keys, *protected_keys]))
    if len(all_keys) * trials > cap:
        raise HostedHarnessError(
            "fix_verify_too_many_scenarios",
            f"This baseline run has {len(all_keys)} scenarios to check {trials} times"
            f" each, above the {cap}-call limit.",
            status_code=422,
        )
    clean_summary = (summary or "").strip()[:OUTSIDE_SUMMARY_MAX]
    # Outside the transaction: usage check may contact the billing service.
    require_harness_call_usage(environment)
    estimated_budget_usd = _estimated_verify_budget_usd(
        environment, len(all_keys), runs=trials
    )
    with transaction.atomic():
        advisory_xact_lock(
            f"simulate.agent_fix.org_admission:{environment.organization_id}"
        )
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
        enforce_org_epoch_admission(
            environment.organization_id,
            requested_budget_usd=estimated_budget_usd,
            count_queue=False,
            count_monthly_runs=False,
            check_rate=True,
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
            budget_usd=float(estimated_budget_usd),
            max_minutes=default_max_minutes(split.total_count * trials),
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
            "repeats": trials,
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
                notify_user_ids=[str(user.id)] if notify_me and user else [],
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
        schedule_epoch_update(fix_run, event="created")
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


def _start_verify_workflow(
    fix_run_id: str, *, needs_recheck_prepare: bool = False
) -> None:
    try:
        start_agent_fix_verify_workflow(
            fix_run_id, needs_recheck_prepare=needs_recheck_prepare
        )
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


def _parse_conflicting_files(stderr: str) -> list[str]:
    files: list[str] = []
    for line in stderr.splitlines():
        text = line.strip()
        for pattern in _CONFLICT_PATTERNS:
            match = pattern.match(text)
            if match:
                path = match.group(1).strip()
                if path and path not in files:
                    files.append(path)
                break
        if len(files) >= 50:
            break
    return files


def _apply_patch_to_files(
    current_files: dict[str, bytes], patch: bytes
) -> tuple[dict[str, bytes] | None, list[str]]:
    """Run ``git apply --check`` then ``git apply`` in an isolated temporary directory
    with path-traversal, symlink, and tree-size checks. Must run in a Temporal activity,
    never in a Django HTTP request thread."""
    max_bytes = settings.AGENT_FIX_MAX_TREE_BYTES
    max_files = settings.AGENT_FIX_MAX_TREE_FILES
    with tempfile.TemporaryDirectory(prefix="agent-fix-recheck-") as temp:
        root = Path(temp).resolve()
        for rel_path, content in current_files.items():
            parts = rel_path.split("/")
            if any(part in ("", ".", "..") or part.lower() == ".git" for part in parts):
                raise HostedHarnessError(
                    "fix_tree_invalid",
                    f"the tree has an invalid path: {rel_path}",
                    status_code=400,
                )
            target = (root / rel_path).resolve()
            if not target.is_relative_to(root):
                raise HostedHarnessError(
                    "fix_tree_invalid",
                    f"the tree has an invalid path: {rel_path}",
                    status_code=400,
                )
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)

        git_env = {
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "HOME": str(root),
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_CEILING_DIRECTORIES": str(root.parent),
        }
        try:
            check = subprocess.run(
                ["git", "apply", "--check", "--binary", "-"],
                cwd=str(root),
                env=git_env,
                input=patch,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if check.returncode != 0:
                stderr = check.stderr.decode("utf-8", "replace")
                return None, _parse_conflicting_files(stderr)

            applied = subprocess.run(
                ["git", "apply", "--binary", "-"],
                cwd=str(root),
                env=git_env,
                input=patch,
                capture_output=True,
                timeout=60,
                check=False,
            )
            if applied.returncode != 0:
                stderr = applied.stderr.decode("utf-8", "replace")
                return None, _parse_conflicting_files(stderr)
        except (FileNotFoundError, subprocess.TimeoutExpired) as exc:
            raise HostedHarnessError(
                "fix_recheck_apply_unavailable",
                "Could not apply the saved patch in the worker environment. Try again.",
                status_code=503,
                retryable=True,
            ) from exc

        patched: dict[str, bytes] = {}
        total_bytes = 0
        for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
            for name in list(dirnames):
                full_dir = Path(dirpath) / name
                if full_dir.is_symlink():
                    raise HostedHarnessError(
                        "fix_tree_invalid",
                        "the rebased patch created a symlink, which is not allowed",
                        status_code=400,
                    )
            for name in filenames:
                full = Path(dirpath) / name
                if full.is_symlink():
                    raise HostedHarnessError(
                        "fix_tree_invalid",
                        "the rebased patch created a symlink, which is not allowed",
                        status_code=400,
                    )
                rel = full.relative_to(root).as_posix()
                if any(part.lower() == ".git" for part in rel.split("/")):
                    raise HostedHarnessError(
                        "fix_tree_invalid",
                        f"the rebased patch touches a forbidden path: {rel}",
                        status_code=400,
                    )
                data = full.read_bytes()
                total_bytes += len(data)
                if len(patched) + 1 > max_files or total_bytes > max_bytes:
                    raise HostedHarnessError(
                        "fix_tree_too_large",
                        "the rebased candidate tree exceeds the size limit",
                        status_code=413,
                    )
                patched[rel] = data
        if not patched:
            raise HostedHarnessError(
                "fix_tree_empty",
                "the rebased candidate tree has no files",
                status_code=400,
            )
        return patched, []


def start_recheck_fix_run(
    original: AgentFixRun,
    *,
    user: Any,
    notify_me: bool = False,
) -> AgentFixRun:
    """Start a stale re-check of ``original``'s verified winner on the environment's
    current agent version.

    Does ZERO git/archive work in the HTTP request thread: schedules
    ``AgentFixVerifyWorkflow`` with ``needs_recheck_prepare=True`` so patch validation
    and ``git apply`` run inside the ``prepare_agent_fix_recheck`` Temporal activity.
    """
    if original.state in AgentFixRun.ACTIVE_STATES or (
        is_outside_attempt(original) and original.state != AgentFixRun.State.READY
    ):
        raise HostedHarnessError(
            "fix_recheck_not_ready",
            "Only a finished epoch with a verified winner can be re-checked.",
            status_code=409,
        )
    if original.closed_as:
        raise HostedHarnessError(
            "fix_recheck_closed",
            "Reopen this epoch before re-checking its change.",
            status_code=409,
        )
    if (original.request or {}).get("variation_parents"):
        raise HostedHarnessError(
            "fix_recheck_variations_unavailable",
            "This epoch used temporary variation scenarios that are no longer in the"
            " suite. Start a new epoch from the current version.",
            status_code=422,
        )
    winner = fix_winner(original)
    if winner is None or not winner.patch_object_key:
        raise HostedHarnessError(
            "fix_recheck_no_patch",
            "This epoch has no saved winning patch to re-check.",
            status_code=422,
        )
    if winner.pull_request_url:
        raise HostedHarnessError(
            "fix_already_shipped",
            "A pull request is already open for this epoch.",
            status_code=409,
        )
    environment = original.environment
    if environment is None or environment.deleted:
        raise HostedHarnessError(
            "fix_source_not_a_run",
            "This epoch's environment is no longer available.",
            status_code=404,
        )
    if environment.state != HostedHarnessJob.State.COMPLETED:
        raise HostedHarnessError(
            "environment_not_ready",
            "This environment must finish building before you can re-check a change.",
            status_code=409,
        )
    agent_kind(environment)
    current_version = environment.agent_version
    if current_version is None or current_version.deleted:
        raise HostedHarnessError(
            "environment_agent_unversioned",
            "This environment has no current agent version to re-check against.",
            status_code=422,
        )
    if not agent_moved_on(original):
        raise HostedHarnessError(
            "fix_not_stale",
            "The agent has not moved on since this epoch ran.",
            status_code=409,
        )
    if blocked := active_fix_blocker(environment):
        raise blocked
    all_keys = recheck_required_keys(original)
    if not all_keys:
        raise HostedHarnessError(
            "fix_verify_no_scenarios",
            "This epoch has no scenarios to re-check.",
            status_code=422,
        )
    cap = max_executions_per_run()
    if len(all_keys) > cap:
        raise HostedHarnessError(
            "fix_verify_too_many_scenarios",
            f"This re-check needs {len(all_keys)} scenarios, above the {cap}-scenario limit.",
            status_code=422,
        )
    reused_baseline = reusable_recheck_baseline(original, current_version.id, all_keys)
    require_harness_call_usage(environment)

    orig_req = FixRequest.model_validate(original.request)
    orig_number = AgentFixRun.no_workspace_objects.filter(
        environment_id=environment.id, created_at__lte=original.created_at
    ).count()
    suite_version_id = original.suite_version_id or (
        original.source_run.suite_version_id
        if original.source_run_id and original.source_run is not None
        else environment.suite_version_id
    )
    estimated_budget_usd = _estimated_verify_budget_usd(
        environment, len(all_keys), runs=2 if reused_baseline is None else 1
    )
    with transaction.atomic():
        advisory_xact_lock(
            f"simulate.agent_fix.org_admission:{environment.organization_id}"
        )
        advisory_xact_lock(f"agent-fix-recheck:{environment.id}")
        if blocked := active_fix_blocker(environment):
            raise blocked
        enforce_org_epoch_admission(
            environment.organization_id,
            requested_budget_usd=estimated_budget_usd,
            count_queue=False,
            count_monthly_runs=False,
            check_rate=True,
        )
        recheck_request = FixRequest(
            target_scenario_keys=list(orig_req.target_scenario_keys),
            protected_scenario_keys=list(orig_req.protected_scenario_keys),
            held_back_scenario_keys=list(orig_req.held_back_scenario_keys),
            locked_version_id=orig_req.locked_version_id,
            failing_sub_goals=list(orig_req.failing_sub_goals),
            surfaces=list(orig_req.surfaces),
            locked_paths=list(orig_req.locked_paths),
            budget_usd=float(estimated_budget_usd),
            max_minutes=default_max_minutes(len(all_keys)),
            evidence=list(orig_req.evidence),
            recheck=RecheckSpec(
                source_fix_run_id=original.id,
                source_fix_run_number=orig_number or None,
                source_candidate_id=winner.id,
                target_agent_version_id=current_version.id,
                target_version_number=current_version.version_number,
                reused_baseline_run_id=(
                    reused_baseline.id if reused_baseline is not None else None
                ),
            ),
        )
        plan = {
            "target": max(
                0,
                len(orig_req.target_scenario_keys)
                - len(orig_req.held_back_scenario_keys),
            ),
            "held_back": len(orig_req.held_back_scenario_keys),
            "must_pass": len(orig_req.protected_scenario_keys),
            "protected": len(orig_req.protected_scenario_keys),
            "max_candidates": 1,
            "repeats": 1,
            "baseline_spread_pts": 0,
        }
        subscribers = [str(user.id)] if notify_me and user is not None else []
        try:
            fix_run = AgentFixRun.no_workspace_objects.create(
                organization_id=environment.organization_id,
                workspace_id=environment.workspace_id,
                environment=environment,
                source_run=reused_baseline,
                base_agent_version=current_version,
                suite_version_id=suite_version_id,
                created_by=user,
                state=AgentFixRun.State.RUNNING,
                stage="recheck_prepare",
                step=FixStep.VERIFY.value,
                plan=plan,
                request=recheck_request.model_dump(mode="json"),
                started_at=timezone.now(),
                notify_user_ids=dedupe_notify_user_ids(subscribers),
            )
        except IntegrityError as exc:
            if "uniq_active_agent_fix_per_environment" not in str(exc):
                raise
            raise HostedHarnessError(
                "fix_run_active",
                "this environment already has an epoch in progress",
                status_code=409,
            ) from exc
        fix_run_id = str(fix_run.id)
        schedule_epoch_update(fix_run, event="created")
        transaction.on_commit(
            lambda: _start_verify_workflow(fix_run_id, needs_recheck_prepare=True)
        )
    logger.info(
        "agent_fix_recheck_started",
        fix_run=str(fix_run.id),
        source_fix_run=str(original.id),
        target_version=str(current_version.id),
        reused_baseline=str(reused_baseline.id) if reused_baseline else None,
    )
    fix_run.refresh_from_db()
    return fix_run


def _mark_recheck_verify_stage(fix_run: AgentFixRun) -> None:
    """Move an active recheck run onto the verify stage and push an update once."""
    with transaction.atomic():
        updated = (
            AgentFixRun.no_workspace_objects.filter(
                id=fix_run.id, state__in=AgentFixRun.ACTIVE_STATES
            )
            .exclude(stage="recheck_verify")
            .update(stage="recheck_verify", updated_at=timezone.now())
        )
        if updated:
            fix_run.stage = "recheck_verify"
            schedule_epoch_update(fix_run, event="stage_changed")


def prepare_recheck_candidate(fix_run_id: str) -> bool:
    """Temporal activity step: verify stored patch sha256, validate current version
    archive against tree limits, apply patch via ``git apply --check`` + ``git apply``,
    and create the rebased candidate ``AgentVersion``.

    Returns True if the run reached a terminal state (e.g. ``fix_patch_conflict``),
    or False when ready to proceed to check runs.
    """
    fix_run = (
        AgentFixRun.no_workspace_objects.select_related(
            "environment", "base_agent_version"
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

    req = FixRequest.model_validate(fix_run.request)
    spec = req.recheck
    if spec is None:
        return False
    if (
        fix_run.stage == "recheck_verify"
        and spec.rebased_candidate_version_id is not None
        and fix_run.candidates.filter(attempt=1).exists()
    ):
        return False

    existing_candidate = (
        fix_run.candidates.select_related("agent_version").filter(attempt=1).first()
    )
    if existing_candidate is not None and spec.rebased_candidate_version_id is not None:
        kind = agent_kind(fix_run.environment)
        preflight_status = kind.check(existing_candidate.agent_version)
        if preflight_status != "passed":
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_recheck_preflight_failed",
                    "message": "The rebased candidate did not pass preflight checks.",
                },
            )
            return True
        _mark_recheck_verify_stage(fix_run)
        return False

    source_candidate = (
        AgentFixCandidate.no_workspace_objects.select_related("fix_run")
        .filter(id=spec.source_candidate_id, fix_run_id=spec.source_fix_run_id)
        .first()
    )
    if source_candidate is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_recheck_source_missing",
                "message": "The original winning candidate is no longer available.",
            },
        )
        return True

    target_runtime = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=spec.target_agent_version_id
    ).first()
    if target_runtime is None:
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_recheck_target_missing",
                "message": "The current agent version has no readable source runtime.",
            },
        )
        return True

    try:
        # 1) Verify original patch digest (sha256).
        original_patch = verified_candidate_patch(source_candidate)
        # 2) Acquire current agent version source archive and validate tree limits.
        current_archive, current_commit = acquire_source_archive(
            fix_run.organization_id,
            fix_run.workspace_id,
            version_source(target_runtime),
            label=f"recheck-{fix_run.id}",
        )
        current = archive_tree(current_archive)
        # Keep links out of the scratch directory; only regular files can change.
        patched_files, conflicting_files = _apply_patch_to_files(
            current.files, original_patch
        )
        if patched_files is None:
            file_list = (
                f" ({', '.join(conflicting_files[:5])})" if conflicting_files else ""
            )
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_patch_conflict",
                    "message": (
                        "The saved change conflicts with the current agent version"
                        f" and cannot apply cleanly{file_list}."
                    ),
                    "conflicting_files": conflicting_files,
                },
            )
            return True
        rebased = ArchiveTree(patched_files, current.links)
        rebased_patch = candidate_patch(current.files, rebased.files, req.locked_paths)
        patch_key = store_candidate_patch(fix_run, 1, rebased_patch)
        counted = counted_files(fix_run, rebased_patch)
        kind = agent_kind(fix_run.environment)
        prepared = kind.prepare_candidate(
            fix_run, rebased.files, attempt=1, links=rebased.links
        )
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={"code": exc.code, "message": exc.message},
        )
        return True

    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if locked.state not in AgentFixRun.ACTIVE_STATES:
            return True
        if locked.state == AgentFixRun.State.STOPPING:
            locked.state = AgentFixRun.State.STOPPED
            locked.finished_at = timezone.now()
            locked.save(update_fields=["state", "finished_at", "updated_at"])
            schedule_epoch_update(locked, event="state_changed")
            transaction.on_commit(lambda: notify_fix_run_completed(locked.id))
            return True
        candidate = locked.candidates.filter(attempt=1).first()
        if candidate is None:
            version = kind.candidate_version(locked, prepared, attempt=1)
            candidate = AgentFixCandidate.no_workspace_objects.create(
                fix_run=locked,
                attempt=1,
                agent_version=version,
                patch_object_key=patch_key,
                changed_files=(
                    None if counted is None else [list(one) for one in counted]
                ),
                summary=source_candidate.summary,
                outcome=CandidateOutcome.PENDING.value,
            )
        updated_recheck = {
            **(locked.request.get("recheck") or {}),
            "rebased_candidate_version_id": str(candidate.agent_version_id),
            "rebased_base_commit": current_commit
            or str((target_runtime.source or {}).get("commit_sha") or ""),
        }
        locked.request = {**locked.request, "recheck": updated_recheck}
        locked.save(update_fields=["request", "updated_at"])

    preflight_status = kind.check(candidate.agent_version)
    if preflight_status != "passed":
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_recheck_preflight_failed",
                "message": "The rebased candidate did not pass preflight checks.",
            },
        )
        return True
    _mark_recheck_verify_stage(fix_run)
    return False


def _in_most_trials(row: LaunchScenario | None) -> bool | None:
    """A scenario's result in most of its trials, the one rule both versions are read by."""
    return majority_passed(row.trial_outcomes) if row is not None else None


def _pass_rate(
    keys: Sequence[str], results_by_key: Mapping[str, LaunchScenario]
) -> tuple[int, int, float]:
    judged = [
        verdict
        for key in keys
        if (verdict := _in_most_trials(results_by_key.get(key))) is not None
    ]
    if not judged:
        return 0, 0, 0.0
    passed = sum(judged)
    return passed, len(judged), passed / len(judged)


def _below_valid_floor(judged: int, total: int) -> bool:
    return total == 0 or (judged / total) < MIN_VALID_SHARE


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
    req = FixRequest.model_validate(fix_run.request)
    if req.recheck is not None:
        return _advance_recheck(fix_run, req)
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
        cap = max_executions_per_run()
        all_keys = list(
            dict.fromkeys(
                [
                    *req.held_back_scenario_keys,
                    *req.target_scenario_keys,
                    *req.protected_scenario_keys,
                ]
            )
        )
        # Frozen at start; a run started before trials were repeated keeps its one trial.
        trials = int((fix_run.plan or {}).get("repeats") or 1)
        if len(all_keys) * trials > cap:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_verify_too_many_scenarios",
                    "message": (
                        f"This verification needs {len(all_keys)} scenarios {trials}"
                        f" times each, above the {cap}-call limit."
                    ),
                },
            )
            return True
        try:
            check_run, _created = create_selected_harness_run(
                fix_run.environment,
                scenario_keys=all_keys,
                trials=trials,
                # The baseline run's seed: the same seed draws the same personas again.
                seed=source_run.seed,
                idempotency_key=f"verify-change:{fix_run.id}",
                picks=VersionPicks(
                    agent_version_id=spec.candidate_agent_version_id,
                    environment_version_id=source_run.environment_version_id,
                    suite_version_id=fix_run.suite_version_id
                    or source_run.suite_version_id,
                ),
                fix_run=fix_run,
                for_agent_fix=True,
                apply_policy=False,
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


def _advance_recheck(fix_run: AgentFixRun, req: FixRequest) -> bool:
    """Advance a stale re-check run: optional step-1 baseline on the current version
    (skipped when a matching baseline run was reused), then step-2 check run on the
    rebased candidate version, then score and finish."""
    spec = req.recheck
    assert spec is not None
    if spec.rebased_candidate_version_id is None:
        if prepare_recheck_candidate(str(fix_run.id)):
            return True
        fix_run.refresh_from_db()
        req = FixRequest.model_validate(fix_run.request)
        spec = req.recheck
        if spec is None or spec.rebased_candidate_version_id is None:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_recheck_prepare_failed",
                    "message": "Rebased candidate could not be prepared.",
                },
            )
            return True

    all_keys = list(
        dict.fromkeys(
            [
                *req.held_back_scenario_keys,
                *req.target_scenario_keys,
                *req.protected_scenario_keys,
            ]
        )
    )
    deadline = (fix_run.started_at or fix_run.created_at) + timedelta(
        minutes=req.max_minutes
    )

    # Step 1: Resolve baseline run (reused user run or 2-step baseline check run).
    baseline_run: HostedHarnessJob | None = None
    if spec.reused_baseline_run_id is not None:
        baseline_run = fix_run.source_run
        if (
            baseline_run is None
            or baseline_run.deleted
            or baseline_run.state != HostedHarnessJob.State.COMPLETED
        ):
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_source_deleted",
                    "message": "The baseline run for this re-check is no longer available.",
                },
            )
            return True
    else:
        baseline_run = (
            HostedHarnessJob.no_workspace_objects.filter(
                fix_run=fix_run,
                agent_version_id=spec.target_agent_version_id,
                fix_label=RECHECK_BASELINE_LABEL,
            )
            .order_by("-created_at")
            .first()
        )
        if baseline_run is None:
            try:
                baseline_run, _ = create_selected_harness_run(
                    fix_run.environment,
                    scenario_keys=all_keys,
                    trials=1,
                    idempotency_key=f"recheck-base:{fix_run.id}",
                    picks=VersionPicks(
                        agent_version_id=spec.target_agent_version_id,
                        environment_version_id=fix_run.environment.environment_version_id,
                        suite_version_id=fix_run.suite_version_id
                        or fix_run.environment.suite_version_id,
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
            HostedHarnessJob.no_workspace_objects.filter(id=baseline_run.id).update(
                fix_label=RECHECK_BASELINE_LABEL
            )
            if baseline_run.state == HostedHarnessJob.State.QUEUED:
                _dispatch_check_run(baseline_run)
            return False
        if baseline_run.state not in FINISHED_RUN_STATES:
            if timezone.now() >= deadline:
                close_fix_run(
                    fix_run.id,
                    AgentFixRun.State.FAILED,
                    failure={
                        "code": "fix_verify_timeout",
                        "message": f"re-check took over {req.max_minutes} minutes",
                    },
                )
                return True
            if baseline_run.state == HostedHarnessJob.State.QUEUED:
                _dispatch_check_run(baseline_run)
            return False
        if baseline_run.state == HostedHarnessJob.State.CANCELED:
            close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
            return True
        if baseline_run.state != HostedHarnessJob.State.COMPLETED:
            failure = (
                baseline_run.failure
                if isinstance(baseline_run.failure, Mapping)
                else {}
            )
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": str(failure.get("code") or "fix_recheck_baseline_failed"),
                    "message": str(
                        failure.get("message")
                        or "The current-version baseline check run did not finish."
                    ),
                },
            )
            return True
        if fix_run.source_run_id is None:
            AgentFixRun.no_workspace_objects.filter(
                id=fix_run.id, source_run__isnull=True
            ).update(source_run=baseline_run)
            fix_run.source_run = baseline_run

    # Step 2: Run the rebased candidate on the same environment/suite version.
    cand_run = (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run,
            agent_version_id=spec.rebased_candidate_version_id,
            fix_label=RECHECK_CANDIDATE_LABEL,
        )
        .order_by("-created_at")
        .first()
    )
    if cand_run is None:
        try:
            cand_run, _ = create_selected_harness_run(
                fix_run.environment,
                scenario_keys=all_keys,
                trials=1,
                idempotency_key=f"recheck-cand:{fix_run.id}",
                picks=VersionPicks(
                    agent_version_id=spec.rebased_candidate_version_id,
                    environment_version_id=baseline_run.environment_version_id,
                    suite_version_id=baseline_run.suite_version_id,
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
        HostedHarnessJob.no_workspace_objects.filter(id=cand_run.id).update(
            fix_label=RECHECK_CANDIDATE_LABEL
        )
        if cand_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(cand_run)
        return False

    if cand_run.state not in FINISHED_RUN_STATES:
        if timezone.now() >= deadline:
            close_fix_run(
                fix_run.id,
                AgentFixRun.State.FAILED,
                failure={
                    "code": "fix_verify_timeout",
                    "message": f"re-check took over {req.max_minutes} minutes",
                },
            )
            return True
        if cand_run.state == HostedHarnessJob.State.QUEUED:
            _dispatch_check_run(cand_run)
        return False

    if cand_run.state == HostedHarnessJob.State.CANCELED:
        close_fix_run(fix_run.id, AgentFixRun.State.STOPPED)
        return True
    if cand_run.state != HostedHarnessJob.State.COMPLETED:
        failure = cand_run.failure if isinstance(cand_run.failure, Mapping) else {}
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": str(failure.get("code") or "fix_verify_check_failed"),
                "message": str(
                    failure.get("message")
                    or "The re-check candidate run did not finish."
                ),
            },
        )
        return True

    return _score_and_finish(fix_run, baseline_run, cand_run, req)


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

    base_h_pass = base_h_n = cand_h_pass = cand_h_n = 0
    base_held_rate = cand_held_rate = 0.0
    if held_keys:
        base_h_pass, base_h_n, base_held_rate = _pass_rate(held_keys, base_by_key)
        cand_h_pass, cand_h_n, cand_held_rate = _pass_rate(held_keys, cand_by_key)

    target_total = len(target_eval_keys)
    held_total = len(held_keys)
    target_short = _below_valid_floor(cand_t_n, target_total)
    held_short = bool(held_keys) and _below_valid_floor(cand_h_n, held_total)
    if target_short or held_short:
        shortfalls: list[str] = []
        short_keys: list[str] = []
        if target_short:
            shortfalls.append(f"target {cand_t_n}/{target_total} judged")
            short_keys.extend(target_eval_keys)
        if held_short:
            shortfalls.append(f"held-back {cand_h_n}/{held_total} judged")
            short_keys.extend(held_keys)
        unjudged_keys = [
            key
            for key in dict.fromkeys(short_keys)
            if _in_most_trials(cand_by_key.get(key)) is None
        ]
        dominant_error = dominant_unjudged_failure(check_run, unjudged_keys)
        floor_pct = round(MIN_VALID_SHARE * 100)
        detail = f"{', '.join(shortfalls)}; need at least {floor_pct}%"
        if dominant_error is not None:
            error_code, error_count = dominant_error
            detail = f"{detail}; dominant error: {error_code} ({error_count})"
        close_fix_run(
            fix_run.id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_verify_unjudged",
                "message": f"Too few verification scenarios were judged ({detail}).",
            },
        )
        logger.warning(
            "agent_fix_verify_unjudged",
            fix_run=str(fix_run.id),
            check_run=str(check_run.id),
            target_judged=cand_t_n,
            target_total=target_total,
            held_judged=cand_h_n,
            held_total=held_total,
            dominant_error=dominant_error[0] if dominant_error is not None else None,
            dominant_error_count=dominant_error[1] if dominant_error is not None else 0,
        )
        return True

    target_pass_rate = (round(base_target_rate, 4), round(cand_target_rate, 4))
    held_back_pass_rate: tuple[float, float] | None = (
        (round(base_held_rate, 4), round(cand_held_rate, 4)) if held_keys else None
    )

    must_pass_regressions: list[str] = []
    for key in req.protected_scenario_keys:
        base_row = base_by_key.get(key)
        cand_row = cand_by_key.get(key)
        cand_passed = _in_most_trials(cand_row)
        if _in_most_trials(base_row) is True:
            # A case missing from the check run is unjudged, like one with undecided trials.
            if cand_row is None or cand_passed is None:
                must_pass_regressions.append(f"{key}: unjudged")
            elif cand_passed is False:
                if cand_row.failing_sub_goals:
                    for sub_goal in cand_row.failing_sub_goals:
                        must_pass_regressions.append(f"{key}: {sub_goal}")
                else:
                    must_pass_regressions.append(f"{key}: failed")

    # A target the baseline failed in most of its trials has to pass in most of the
    # candidate's; one the baseline passed in most has only to keep passing.
    to_fix = [
        key
        for key in target_eval_keys
        if _in_most_trials(base_by_key.get(key)) is not True
    ]
    nothing_to_fix = False
    if to_fix:
        _, _, base_fix_rate = _pass_rate(to_fix, base_by_key)
        _, cand_fix_n, cand_fix_rate = _pass_rate(to_fix, cand_by_key)
        fix_set = set(to_fix)
        to_keep = [key for key in target_eval_keys if key not in fix_set]
        target_ok = (
            cand_fix_n > 0
            and cand_fix_rate > base_fix_rate
            and not any(
                _in_most_trials(cand_by_key.get(key)) is False for key in to_keep
            )
        )
    else:
        # Every target passed in most baseline trials. A baseline with no failing
        # scenario (a regression check) or a re-check only has to hold them; any
        # other has nothing a change could fix.
        nothing_to_fix = req.recheck is None and any(
            base_by_key[key].failing_sub_goals
            for key in target_eval_keys
            if key in base_by_key
        )
        target_ok = (
            not nothing_to_fix and cand_t_n > 0 and cand_target_rate >= base_target_rate
        )
    held_ok = (
        cand_held_rate >= base_held_rate if held_back_pass_rate is not None else True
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
                detail=f"{cand_h_pass}/{cand_h_n} passed (baseline {base_h_pass}/{base_h_n})",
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
        if nothing_to_fix:
            reasons.append("every target already passed in most baseline trials")
        elif not target_ok:
            reasons.append("target pass rate did not improve")
        if not held_ok:
            reasons.append("held-back pass rate regressed")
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
    if req.recheck is not None:
        target_label = (
            f"v{req.recheck.target_version_number}"
            if req.recheck.target_version_number is not None
            else "the current version"
        )
        summary = (
            f"Re-checked on {target_label}: target {round(base_target_rate * 100)}% →"
            f" {round(cand_target_rate * 100)}% with no must-pass regressions."
            if accepted
            else f"Re-check on {target_label} did not pass: {reason}."
        )
    else:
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
            schedule_epoch_update(locked, event="state_changed")
            transaction.on_commit(lambda: notify_fix_run_completed(locked.id))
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
        schedule_epoch_update(locked, event="state_changed")
    notify_fix_run_completed(fix_run.id)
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
    from simulate.services.hosted_harness_ingress import public_base_url

    retry = run.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(run.id),
            public_base_url(),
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

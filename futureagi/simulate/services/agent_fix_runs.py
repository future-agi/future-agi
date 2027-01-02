"""Start, stop and close "Fix my agent" runs, and make a candidate the default."""

import io
import math
import tempfile
from collections.abc import Collection, Sequence
from copy import deepcopy
from decimal import Decimal
from functools import partial
from typing import Any

import structlog
from django.conf import settings
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone

from model_hub.models.develop_dataset import Row
from simulate.models import (
    AgentFixCandidate,
    AgentFixRun,
    HarnessAgentVersionRuntime,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
    Scenarios,
)
from simulate.pydantic_schemas.agent_fix import (
    BUDGET_CREDITS_MAX,
    MAX_MINUTES_MAX,
    VARIATIONS_PER_CASE,
    EvalGrading,
    FixRequest,
    Surface,
    model_key,
    variations_per_case_for,
)
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    UNVERIFIED_SOURCE_MESSAGE,
    SplitHistory,
    active_fix_blocker,
    candidate_display_number,
    carried_held_back_keys,
    committed_usd,
    default_max_minutes,
    environment_split_history,
    eval_review,
    fewest_failing_cases,
    fix_deadline,
    held_back_keys,
    is_continuable,
    is_outside_attempt,
    is_recheck,
    is_retryable,
    launch_blocker,
    lineage_budget_usd,
    lineage_spent_usd,
    measured_automatically,
    models_called,
    org_epoch_admission_blocker,
    overridable_regressions,
    recent_lost_models,
    resume_segment,
    retries_taking_the_retry,
    source_run_scan,
    source_run_usage,
    suite_excused_sub_goals,
    variations_blocker,
    was_the_retry,
    with_spend,
    written_variations,
)
from simulate.selectors.evidence_import import evidence_origins
from simulate.services.agent_epoch_constraints import (
    agent_for_environment,
    agent_for_version,
    enforce_agent_epoch_constraints,
    read_epoch_constraints,
)
from simulate.services.agent_fix_agents import agent_kind
from simulate.services.agent_fix_notify import (
    dedupe_notify_user_ids,
    notify_fix_run_completed,
)
from simulate.services.agent_fix_tree import TreeCheck, require_tree_within_limits
from simulate.services.alk_simulate_ingestion import GROUPED_SCENARIOS_ORIGIN
from simulate.services.harness_agent_versions import (
    advisory_xact_lock,
    discard_agent_version,
    make_default,
)
from simulate.services.harness_usage import (
    require_agent_fix_usage,
    require_harness_authoring,
)
from simulate.services.harness_versioning.locked_versions import (
    run_locked_version,
    run_test_keys,
)
from simulate.services.hosted_harness import (
    HostedHarnessError,
    max_executions_per_run,
    request_cancellation,
)
from simulate.services.hosted_harness_conversation import CHAT_CHECKPOINT_MAX_SCENARIOS
from simulate.services.hosted_harness_gateway import HostedHarnessGateway
from simulate.temporal.client import (
    cancel_agent_fix_workflow,
    cancel_hosted_harness_gateway_workflow,
    signal_agent_fix_ended,
    start_agent_fix_workflow,
)
from simulate.utils.websocket_notifications import (
    acquire_epoch_queue_debounce,
    notify_epoch_queue_changed,
    schedule_epoch_update,
)

logger = structlog.get_logger(__name__)

# Minimum remaining wall-time floor when continuing a budget-paused Epoch without
# adding extra minutes, so the resumed sandbox does not immediately hit OUT_OF_TIME.
_MIN_CONTINUE_SEGMENT_MINUTES = 15


def locked_test_keys(source_run: HostedHarnessJob) -> frozenset[str]:
    """The run's scenarios that may never be must-pass: its locked version's test split,
    or off a locked version, cases an earlier lock tested or earlier Epochs on this
    environment held back."""
    locked_version = run_locked_version(source_run)
    if locked_version is not None:
        return locked_version.test_keys
    return run_test_keys(source_run, None) | carried_held_back_keys(
        source_run.environment_id
    )


def all_in_test_split(cases: int, *, picked: bool = True) -> HostedHarnessError:
    """The refusal of a fix whose every failing case is in the test split: it would have
    nothing to learn from. A user who ``picked`` the cases is told how to pick others."""
    subject = (
        "The only failing case is" if cases == 1 else f"All {cases} failing cases are"
    )
    message = (
        f"{subject} in the test split. Pick failing cases from the train split."
        if picked
        else f"{subject} in the test split, so the Epoch has nothing to learn from."
    )
    return HostedHarnessError(
        "fix_targets_all_test", message, status_code=422, details={"cases": cases}
    )


def all_held_back(cases: int) -> HostedHarnessError:
    """The refusal of an unlocked fix whose every failing case was held back by an earlier
    Epoch on this environment: it would have nothing unseen to learn from."""
    subject = (
        "The only failing case was" if cases == 1 else f"All {cases} failing cases were"
    )
    return HostedHarnessError(
        "fix_targets_held_back",
        f"{subject} held back by an earlier Epoch on this environment, so this Epoch"
        " has nothing to learn from.",
        status_code=422,
        details={"cases": cases},
    )


def _refuse_unverified_scenarios(
    chosen: Sequence[str],
    unverified_only: Collection[str],
    *,
    for_retry: bool = False,
) -> None:
    """Refuse chosen scenarios whose checks are all excused by the suite proof before
    spending credits or baseline check-run sandboxes."""
    if unverified_chosen := list(
        dict.fromkeys(key for key in chosen if key in unverified_only)
    ):
        sample = ", ".join(unverified_chosen[:5])
        extra = (
            f" (+{len(unverified_chosen) - 5} more)"
            if len(unverified_chosen) > 5
            else ""
        )
        action = (
            "Validate the suite's checks and start a new epoch from a fresh run."
            if for_retry
            else "Validate the suite's checks or exclude them before starting an epoch."
        )
        raise HostedHarnessError(
            "fix_scenarios_unverified",
            "All checks on these scenarios are unverified by the suite proof, so an"
            f" epoch cannot grade them: {sample}{extra}. {action}",
            status_code=422,
            details={"scenario_keys": unverified_chosen},
        )


def launch_fix_run(
    source_run: HostedHarnessJob,
    *,
    target_scenario_keys: list[str],
    surfaces: list[Surface],
    locked_paths: list[str],
    budget_usd: float,
    max_minutes: int | None,
    user: Any,
    protected_scenario_keys: Sequence[str] = (),
    allowed_models: Sequence[str] | None = None,
    proposer_model: str | None = None,
    reply_latency_margin_pct: int | None = None,
    cost_margin_pct: int | None = None,
    cost_limit_usd: float | None = None,
    diagnosis_override: str | None = None,
    notify_user_ids: Sequence[str] = (),
    rca_synthesis: str | None = None,
    tree_check: TreeCheck | None = None,
    readable: Collection[str] | None = None,
) -> AgentFixRun:
    """Start fixing the agent of a finished run on the scenarios the user chose; without
    ``max_minutes``, within the time the launch form suggests for the run's suite,
    without ``allowed_models``, locked to the models the run's spans show, and without a
    margin, at the default margin."""
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    # Usage is checked below, to answer with the usage refusal itself.
    if blocked := launch_blocker(
        source_run, usage=False, tree_check=tree_check, defer_tree=True
    ):
        raise blocked
    kind = agent_kind(environment)
    if refused := sorted(set(surfaces) - kind.surfaces):
        raise HostedHarnessError(
            "fix_surface_not_allowed",
            f"an epoch cannot change this agent's {', '.join(refused)}",
            status_code=422,
        )
    base_version_id = kind.base_version_id(source_run)
    agent = agent_for_version(base_version_id) or agent_for_environment(environment)
    constraints = read_epoch_constraints(agent)
    scan = source_run_scan(source_run, agent_version_id=base_version_id)
    ran = {one.key: one for one in scan.scenarios}
    chosen = [*target_scenario_keys, *protected_scenario_keys]
    if readable is not None:
        # Treat unreadable keys identically to absent ones so a coding-agent
        # reader cannot distinguish hidden scenarios or probe their outcomes.
        if any(key not in ran or key not in readable for key in chosen):
            raise HostedHarnessError(
                "fix_targets_unknown",
                "one or more chosen scenarios were not in the run",
                status_code=400,
            )
    elif unknown := [key for key in chosen if key not in ran]:
        raise HostedHarnessError(
            "fix_targets_unknown",
            f"these scenarios were not in the run: {', '.join(unknown)}",
            status_code=400,
        )
    if both := sorted(set(target_scenario_keys) & set(protected_scenario_keys)):
        raise HostedHarnessError(
            "fix_protected_is_target",
            f"a scenario to fix cannot also be protected: {', '.join(both)}",
            status_code=400,
        )
    _refuse_unverified_scenarios(chosen, scan.all_excused_keys)
    # A protected case is the behavior to keep, so it must have been judged and held.
    if unproven := [key for key in protected_scenario_keys if not ran[key].passed]:
        raise HostedHarnessError(
            "fix_protected_not_passed",
            "only a scenario that passed in the run can be protected: "
            f"{', '.join(unproven)}",
            status_code=400,
        )
    locked_version = run_locked_version(source_run)
    tested = run_test_keys(source_run, locked_version)
    # A must-pass case steers the search, so a test-split one would teach the fix. Off a
    # locked version, a case an earlier lock tested is still a test case.
    if set(protected_scenario_keys) & tested:
        raise HostedHarnessError(
            "fix_protected_in_test",
            "Cases in the test split can't be must-pass: the Epoch would learn from"
            " them.",
            status_code=422,
        )
    history = (
        environment_split_history(source_run.environment_id)
        if locked_version is None
        else SplitHistory()
    )
    if locked_version is None and set(protected_scenario_keys) & history.carried:
        raise HostedHarnessError(
            "fix_protected_in_held_back",
            "Cases held back by an earlier Epoch on this environment can't be"
            " must-pass: the Epoch would learn from them.",
            status_code=422,
        )
    by_scenario = {key: ran[key].failing_sub_goals for key in target_scenario_keys}
    failing = list(
        dict.fromkeys(name for names in by_scenario.values() for name in names)
    )
    if not failing:
        raise HostedHarnessError(
            "fix_targets_passed",
            "nothing failed on the chosen scenarios in this run",
            status_code=422,
        )
    failing_cases = sum(1 for names in by_scenario.values() if names)
    held_back = held_back_keys(
        source_run,
        by_scenario,
        locked_version,
        history=history,
        earlier_tested=tested if locked_version is None else None,
    )
    # Refused when every failing case is a test case, not by the count held back: off a
    # lock, split_held_back's sample is no test split.
    if all(key in tested for key, names in by_scenario.items() if names):
        raise all_in_test_split(failing_cases)
    if locked_version is None and all(
        key in tested or key in history.carried
        for key, names in by_scenario.items()
        if names
    ):
        raise all_held_back(failing_cases)
    # Below the floor the fix first writes variations of each failing case.
    floor = settings.AGENT_FIX_MIN_FAILING_CASES
    variations = failing_cases < floor
    if failing_cases < (fewest := fewest_failing_cases()):
        raise HostedHarnessError(
            "fix_targets_too_few",
            f"an epoch needs at least {floor} failing cases "
            f"to be proven; these have {failing_cases}, and it starts from at least "
            f"{fewest} failing cases",
            status_code=422,
        )
    per_case = variations_per_case_for(failing_cases, floor)
    if variations:
        if blocked := variations_blocker(source_run):
            raise blocked
        _require_variation_room(source_run, failing_cases, per_case=per_case)
    if max_minutes is None:
        max_minutes = (
            constraints.max_minutes
            if constraints.max_minutes is not None
            else default_max_minutes(len(ran) + failing_cases * per_case)
        )
    usage = source_run_usage(source_run)
    seen = models_called(usage)
    allowed = list(dict.fromkeys(seen if allowed_models is None else allowed_models))
    # A fix that sees the agent's models with none allowed, or without one the run
    # called, would refuse every candidate once the base version's run showed it.
    if seen and not allowed:
        raise HostedHarnessError(
            "fix_models_empty",
            "allow at least one model: this agent's model calls are traced, and each"
            " must name an allowed model",
            status_code=400,
        )
    kept = {model_key(model) for model in allowed}
    if left_out := [model for model in seen if model_key(model) not in kept]:
        raise HostedHarnessError(
            "fix_models_exclude_source",
            "allow every model this run's agent called, or the epoch would refuse every"
            f" candidate: {', '.join(left_out)}",
            status_code=400,
        )
    enforce_agent_epoch_constraints(
        agent,
        surfaces=surfaces,
        locked_paths=locked_paths,
        allowed_models=allowed,
        seen_models=seen,
    )
    resolved_proposer: str | None = None
    if proposer_model is not None and proposer_model.strip():
        resolved_proposer = proposer_model.strip()
        allowed_engine = list(getattr(settings, "AGENT_FIX_ENGINE_MODELS", ()) or ())
        if resolved_proposer not in allowed_engine:
            raise HostedHarnessError(
                "fix_proposer_model_not_allowed",
                f"proposer_model {resolved_proposer!r} is not an allowed engine model. "
                f"Allowed models: {', '.join(allowed_engine) or 'none configured'}.",
                status_code=400,
            )
    request = FixRequest(
        target_scenario_keys=target_scenario_keys,
        protected_scenario_keys=list(protected_scenario_keys),
        held_back_scenario_keys=held_back,
        locked_version_id=locked_version.id if locked_version else None,
        failing_sub_goals=failing,
        surfaces=surfaces,
        locked_paths=list(dict.fromkeys(locked_paths)),
        budget_usd=budget_usd,
        max_minutes=max_minutes,
        evidence=evidence_origins(environment, target_scenario_keys),
        variations_pending=variations,
        variations_per_case=per_case or VARIATIONS_PER_CASE,
        allowed_models=allowed,
        proposer_model=resolved_proposer,
        reply_latency_margin_pct=(
            constraints.reply_latency_margin_pct
            if reply_latency_margin_pct is None
            else reply_latency_margin_pct
        ),
        cost_margin_pct=(
            constraints.cost_margin_pct if cost_margin_pct is None else cost_margin_pct
        ),
        cost_limit_usd=cost_limit_usd,
        observes_models=bool(seen),
        meters_agent_cost=bool(usage),
        # Only when the sandbox's measuring did export spans: an agent that names no
        # tracing may still have had none of its calls measured.
        measured_automatically=bool(usage) and measured_automatically(source_run),
        diagnosis_override=(diagnosis_override or "").strip() or None,
        rca_synthesis=(rca_synthesis or "").strip() or None,
        excused_sub_goals=suite_excused_sub_goals(
            source_run, base_agent_version_id=base_version_id, scan=scan
        ),
    )
    try:
        request = request.validate_disjoint_scenario_keys()
    except ValueError as exc:
        raise HostedHarnessError(
            "fix_scenarios_overlap",
            str(exc),
            status_code=400,
        ) from exc
    # The engine's model calls bill AI credits. Each check run checks its call rail when it starts.
    require_agent_fix_usage(str(environment.organization_id))
    if variations:
        # The builder's turn that writes the variations bills as authoring.
        require_harness_authoring(str(environment.organization_id))
    # Last, as it may read the stored archive: no candidate of a tree over the limits
    # could be compared with it, so the base version's runs would be paid for nothing.
    if tree_check is None:
        require_tree_within_limits(source_run)
    return create_fix_run(
        source_run,
        base_version_id=base_version_id,
        request=request.model_dump(mode="json"),
        user=user,
        seen_models=seen,
        notify_user_ids=notify_user_ids,
    )


def _require_variation_room(
    source_run: HostedHarnessJob,
    failing_cases: int,
    *,
    per_case: int | None = None,
) -> None:
    """Refuse variations that would not fit: the builder saves the environment's suite with
    them, the fix's suite holds the run's suite with them, and one run plays every failing
    case and its variations once."""
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    suites = (source_run.suite_version_id, environment.suite_version_id)
    largest = max(
        HarnessSuiteMember.no_workspace_objects.filter(suite_version_id=one).count()
        for one in suites
    )
    require_variation_room(largest, failing_cases, per_case=per_case)


def require_variation_room(
    largest: int, failing_cases: int, *, per_case: int | None = None
) -> None:
    """Refuse variations of ``failing_cases`` that would not fit a suite of ``largest``
    scenarios, or one run of the cases and their variations."""
    resolved = (
        per_case
        if per_case is not None
        else (
            variations_per_case_for(failing_cases, settings.AGENT_FIX_MIN_FAILING_CASES)
            or (VARIATIONS_PER_CASE if failing_cases > 0 else 0)
        )
    )
    added = failing_cases * resolved
    if largest + added > CHAT_CHECKPOINT_MAX_SCENARIOS:
        raise HostedHarnessError(
            "scenario_limit_exceeded",
            f"the {added} variations would take the suite past"
            f" {CHAT_CHECKPOINT_MAX_SCENARIOS} scenarios",
            status_code=422,
        )
    max_executions = max_executions_per_run()
    if failing_cases + added > max_executions:
        raise HostedHarnessError(
            "run_too_large",
            f"the run on the failing cases and their variations would pass"
            f" {max_executions} executions",
            status_code=422,
        )


def _is_verify_change(fix_run: AgentFixRun) -> bool:
    return bool((getattr(fix_run, "request", None) or {}).get("verify_change"))


def _source_gone(source_run: HostedHarnessJob | None) -> bool:
    # Deleting a run is a soft delete, so the link stays; the epoch read hides it the same way.
    if source_run is None or bool(getattr(source_run, "deleted", False)):
        return True
    execution = getattr(source_run, "test_execution", None)
    return execution is not None and bool(getattr(execution, "deleted", False))


def retry_fix_run(failed: AgentFixRun, *, user: Any) -> AgentFixRun:
    """Start a failed fix again: a new fix with its request, linked to it, so the check runs
    it finished are reused instead of paid for twice. Retry on a retry that never started
    starts the fix it retried. A fix that wrote variations keeps them, on the same suite
    version."""
    if _is_verify_change(failed) or is_recheck(failed) or not is_retryable(failed):
        raise _retry_refused(failed)
    original = failed.retried_from or failed
    source_run = original.source_run
    if source_run is None or _source_gone(source_run):
        raise HostedHarnessError(
            "fix_source_deleted",
            "the run this epoch started from was deleted",
            status_code=409,
        )
    if blocked := launch_blocker(source_run, usage=False, defer_tree=True):
        raise blocked
    original_request = FixRequest.model_validate(original.request)
    retry_chosen = [
        *original_request.target_scenario_keys,
        *original_request.protected_scenario_keys,
    ]
    source_scan = source_run_scan(
        source_run, agent_version_id=original.base_agent_version_id
    )
    all_excused = set(source_scan.all_excused_keys)
    for var_key, parent_key in original_request.variation_parents.items():
        if parent_key in all_excused:
            all_excused.add(var_key)
    _refuse_unverified_scenarios(retry_chosen, all_excused, for_retry=True)
    current_excused = suite_excused_sub_goals(
        source_run,
        base_agent_version_id=original.base_agent_version_id,
        scan=source_scan,
    )
    # A retry keeps the original frozen excused_sub_goals so reused check runs and new
    # runs compare like for like. Refuse upfront if the live proof now excuses any check
    # required by this epoch beyond the frozen set.
    if original_request.excused_sub_goals is not None:
        frozen = original_request.excused_sub_goals
        has_new_excusal = any(
            set(names) - set(frozen.get(key, ()))
            for key, names in current_excused.items()
        )
    else:
        required_targets = set(original_request.failing_sub_goals)
        has_new_excusal = any(
            set(
                current_excused.get(
                    original_request.variation_parents.get(key, key), ()
                )
            )
            & required_targets
            for key in original_request.target_scenario_keys
        )
    if has_new_excusal:
        raise HostedHarnessError(
            "fix_source_unverified_checks",
            UNVERIFIED_SOURCE_MESSAGE,
            status_code=422,
        )
    require_agent_fix_usage(str(original.organization_id))
    if original_request.variations_pending and original.suite_version_id is None:
        # Imported here: the variations step imports this module.
        from simulate.services.agent_fix_variations import failing_targets

        # The retry asks the builder again, so the launch's checks for that hold again.
        if blocked := variations_blocker(source_run):
            raise blocked
        _require_variation_room(
            source_run,
            len(failing_targets(original)),
            per_case=original_request.variations_per_case,
        )
        require_harness_authoring(str(original.organization_id))
    require_tree_within_limits(source_run)
    # The models the failed fix lost recently, with when: the retry's first launch starts
    # without them. Its last error stays with it.
    lost_models = recent_lost_models(original.engine_notes)
    with transaction.atomic():
        # Serialize retry ownership transfer with late variation-row cleanup on the
        # same private suite by locking the suite version before the fix run.
        if original.suite_version_id is not None:
            HarnessSuiteVersion.no_workspace_objects.select_for_update().filter(
                id=original.suite_version_id
            ).first()
        # Another Retry may have made its retry since this one read the fix. Both lock the
        # original, from either page, so they go one at a time, and only while the retry
        # is free.
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(
            id=original.id
        )
        if not is_retryable(locked):
            raise _retry_refused(locked)
        retry_request = dict(original.request or {})
        if int(retry_request.get("max_minutes") or 0) > MAX_MINUTES_MAX:
            retry_request["max_minutes"] = MAX_MINUTES_MAX
        return create_fix_run(
            source_run,
            base_version_id=original.base_agent_version_id,
            request=retry_request,
            user=user,
            suite_version_id=original.suite_version_id,
            retried_from=original,
            engine_notes={"lost_models": lost_models, "last_error": None}
            if lost_models
            else None,
            notify_user_ids=locked.notify_user_ids or (),
        )


def continue_fix_run(
    original: AgentFixRun,
    *,
    budget_credits: Decimal | int | None = None,
    extra_minutes: int | None = None,
    user: Any,
    notify_me: bool = False,
) -> AgentFixRun:
    """Resume a paused Epoch (``out_of_budget`` or ``out_of_time``) in place.

    Reopens the same ``AgentFixRun`` row under a row lock so candidate history, saved
    checkpoints, completed check runs, and variation rows stay on the same Epoch, while
    anchoring deadlines, sandbox-attempt quotas, and Temporal workflows to the new segment.
    """
    if budget_credits is None and extra_minutes is None:
        raise HostedHarnessError(
            "fix_extension_required",
            "Specify budget_credits, extra_minutes, or both.",
            status_code=400,
        )
    if not is_continuable(original):
        raise HostedHarnessError(
            "fix_not_continuable",
            "Only an epoch that paused at budget or time limit can be continued.",
            status_code=409,
        )
    if extra_minutes is not None and (
        extra_minutes < 1 or extra_minutes > MAX_MINUTES_MAX
    ):
        raise HostedHarnessError(
            "fix_extra_minutes_invalid",
            f"Add between 1 and {MAX_MINUTES_MAX:,} minutes.",
            status_code=400,
        )
    max_total_usd = Decimal(BUDGET_CREDITS_MAX)
    if budget_credits is not None:
        if budget_credits <= 0:
            raise HostedHarnessError(
                "fix_budget_too_low",
                "Choose a positive credit budget.",
                status_code=400,
            )
        if Decimal(budget_credits) > max_total_usd:
            raise HostedHarnessError(
                "fix_budget_cap_exceeded",
                f"Total budget across continuations cannot exceed {BUDGET_CREDITS_MAX:,}"
                " credits.",
                status_code=400,
            )
    source_run = original.source_run
    if source_run is None or _source_gone(source_run):
        raise HostedHarnessError(
            "fix_source_deleted",
            "the run this epoch started from was deleted",
            status_code=409,
        )
    if blocked := launch_blocker(source_run, usage=False, defer_tree=True):
        raise blocked
    # Outside the transaction: checks org AI credits against billing at call time.
    require_agent_fix_usage(str(original.organization_id))
    original_request = FixRequest.model_validate(original.request)
    if original_request.variations_pending and original.suite_version_id is None:
        from simulate.services.agent_fix_variations import failing_targets

        if blocked := variations_blocker(source_run):
            raise blocked
        _require_variation_room(
            source_run,
            len(failing_targets(original)),
            per_case=original_request.variations_per_case,
        )
        require_harness_authoring(str(original.organization_id))
    require_tree_within_limits(source_run)

    try:
        with transaction.atomic():
            advisory_xact_lock(
                f"simulate.agent_fix.org_admission:{original.organization_id}"
            )
            locked = AgentFixRun.no_workspace_objects.select_for_update().get(
                id=original.id
            )
            if locked.state not in AgentFixRun.PAUSE_STATES:
                raise HostedHarnessError(
                    "fix_not_continuable",
                    "Only an epoch that paused at budget or time limit can be continued.",
                    status_code=409,
                )
            if locked.closed_as:
                raise HostedHarnessError(
                    "fix_run_closed",
                    "Reopen this epoch before continuing it.",
                    status_code=409,
                )
            if retries_taking_the_retry(locked.id).exists():
                raise HostedHarnessError(
                    "fix_already_continued",
                    "This epoch was already continued.",
                    status_code=409,
                )
            prior_spent_usd = lineage_spent_usd(locked)
            if locked.retried_from_id is not None:
                own_row = with_spend(
                    AgentFixRun.no_workspace_objects.filter(id=locked.id).only(
                        "id", "spent_usd"
                    )
                ).first()
                own_spent_usd = (
                    Decimal(getattr(own_row, "fix_spent_usd", None) or 0)
                    if own_row is not None
                    else Decimal(0)
                )
                ancestor_spent_usd = max(Decimal(0), prior_spent_usd - own_spent_usd)
            else:
                own_spent_usd = prior_spent_usd
                ancestor_spent_usd = Decimal(0)
            prior_committed_usd = max(
                prior_spent_usd, ancestor_spent_usd + committed_usd(locked)
            )
            prev_budget_usd = lineage_budget_usd(locked)
            if locked.state == AgentFixRun.State.OUT_OF_BUDGET:
                if budget_credits is None:
                    raise HostedHarnessError(
                        "fix_budget_required",
                        "Raise the budget to continue an epoch that stopped at budget.",
                        status_code=400,
                    )
                new_total_usd = Decimal(budget_credits)
                if (
                    new_total_usd <= prev_budget_usd
                    or new_total_usd <= prior_committed_usd
                ):
                    min_needed = max(prev_budget_usd, prior_committed_usd)
                    raise HostedHarnessError(
                        "fix_budget_too_low",
                        f"Choose a budget higher than {math.ceil(float(min_needed)):,} credits.",
                        status_code=400,
                    )
            else:
                if not extra_minutes:
                    raise HostedHarnessError(
                        "fix_extra_minutes_required",
                        "Add extra time to continue an epoch that stopped at its time limit.",
                        status_code=400,
                    )
                if budget_credits is not None:
                    new_total_usd = Decimal(budget_credits)
                    if (
                        new_total_usd < prev_budget_usd
                        or new_total_usd < prior_committed_usd
                    ):
                        min_needed = max(prev_budget_usd, prior_committed_usd)
                        raise HostedHarnessError(
                            "fix_budget_too_low",
                            f"Choose a budget of at least {math.ceil(float(min_needed)):,} credits.",
                            status_code=400,
                        )
                else:
                    new_total_usd = prev_budget_usd

            if (
                locked.retried_from_id is not None
                and budget_credits is not None
                and new_total_usd <= prior_spent_usd
            ):
                min_needed = max(prev_budget_usd, prior_committed_usd)
                raise HostedHarnessError(
                    "fix_budget_too_low",
                    f"Choose a budget higher than {math.ceil(float(min_needed)):,} credits.",
                    status_code=400,
                )

            now = timezone.now()
            prev_request = dict(locked.request or {})
            prev_max_minutes = int(prev_request.get("max_minutes") or 0)
            notes = dict(locked.engine_notes or {})
            if locked.state == AgentFixRun.State.OUT_OF_TIME:
                remaining_minutes = 0
            elif locked.started_at is None:
                remaining_minutes = int(
                    notes.get("segment_max_minutes")
                    or prev_max_minutes
                    or _MIN_CONTINUE_SEGMENT_MINUTES
                )
            else:
                paused_at = locked.finished_at or now
                remaining_seconds = max(
                    0.0, (fix_deadline(locked) - paused_at).total_seconds()
                )
                remaining_minutes = max(
                    _MIN_CONTINUE_SEGMENT_MINUTES,
                    math.ceil(remaining_seconds / 60),
                )
            added_minutes = int(extra_minutes or 0)
            new_segment_minutes = min(
                MAX_MINUTES_MAX, remaining_minutes + added_minutes
            )

            if budget_credits is None:
                row_budget_usd = Decimal(
                    str(prev_request.get("budget_usd") or new_total_usd)
                )
            elif locked.retried_from_id is not None:
                row_budget_usd = new_total_usd - ancestor_spent_usd
            else:
                row_budget_usd = new_total_usd
            next_request = {
                **prev_request,
                "budget_usd": float(row_budget_usd),
                "lineage_budget_usd": float(new_total_usd),
                "max_minutes": prev_max_minutes + added_minutes,
            }
            if new_total_usd > prev_budget_usd:
                next_request["continued_from_budget_usd"] = float(prev_budget_usd)
            FixRequest.model_validate(next_request)

            lost_models = recent_lost_models(notes)
            next_segment = resume_segment(notes) + 1
            notes.pop("segment_started_at", None)
            notes.pop("_sandbox_command_id", None)
            if lost_models:
                notes["lost_models"] = lost_models
            else:
                notes.pop("lost_models", None)
            notes["last_error"] = None
            notes["queued_at"] = now.isoformat()
            notes["segment_max_minutes"] = new_segment_minutes
            notes["sandbox_attempt_base"] = int(locked.sandbox_attempt or 0)
            notes["resume_segment"] = next_segment

            subscribers = list(locked.notify_user_ids or [])
            if notify_me and user is not None:
                subscribers.append(str(user.id))

            delta_usd = max(
                Decimal(0),
                (row_budget_usd - own_spent_usd).quantize(Decimal("0.0001")),
            )
            enforce_org_epoch_admission(
                locked.organization_id,
                requested_budget_usd=delta_usd,
                count_queue=True,
                count_monthly_runs=False,
                check_rate=True,
            )

            locked.state = AgentFixRun.State.QUEUED
            locked.stage = ""
            locked.step = ""
            locked.request = next_request
            locked.engine_notes = notes
            locked.failure = None
            locked.report = None
            # Keep any lingering prior-segment sandbox_ref intact so segment N+1's
            # launch()/release() cleans it up instead of orphaning the live sandbox.
            locked.finished_at = None
            locked.token_hash = ""
            locked.token_expires_at = None
            locked.heartbeat_at = None
            locked.notified_at = None
            locked.notify_user_ids = dedupe_notify_user_ids(subscribers)
            locked.save(
                update_fields=[
                    "state",
                    "stage",
                    "step",
                    "request",
                    "engine_notes",
                    "failure",
                    "report",
                    "finished_at",
                    "token_hash",
                    "token_expires_at",
                    "heartbeat_at",
                    "notified_at",
                    "notify_user_ids",
                    "updated_at",
                ]
            )
            schedule_epoch_update(locked, event="state_changed")
            transaction.on_commit(
                lambda: _start_workflow(locked.id, segment=next_segment)
            )
    except IntegrityError as exc:
        if "uniq_active_agent_fix_per_environment" not in str(exc):
            raise
        raise HostedHarnessError(
            "fix_run_active",
            "this environment already has an epoch in progress",
            status_code=409,
        ) from exc
    logger.info(
        "agent_fix_run_continued",
        fix_run=str(locked.id),
        segment=next_segment,
        new_budget_usd=float(new_total_usd),
        segment_max_minutes=new_segment_minutes,
    )
    locked.refresh_from_db()
    return locked


def set_fix_run_disposition(
    fix_run: AgentFixRun, *, closed_as: str | None, user: Any
) -> AgentFixRun:
    """Mark a finished unshipped Epoch superseded or dismissed, or reopen it (``None``).
    Stored orthogonally to ``state`` so reopening restores the original ending."""
    with transaction.atomic():
        locked = (
            AgentFixRun.no_workspace_objects.select_for_update(of=("self",))
            .select_related("environment")
            .prefetch_related("candidates")
            .get(id=fix_run.id)
        )
        previous_closed_as = locked.closed_as
        if locked.state in AgentFixRun.ACTIVE_STATES:
            raise HostedHarnessError(
                "fix_run_active",
                "Wait for this epoch to finish or stop it before closing it.",
                status_code=409,
            )
        if closed_as is not None:
            shipped = any(
                c.pull_request_url
                or (
                    c.outcome == AgentFixCandidate.Outcome.WINNER
                    and locked.environment.agent_version_id == c.agent_version_id
                )
                for c in locked.candidates.all()
            )
            if shipped:
                raise HostedHarnessError(
                    "fix_already_shipped",
                    "This epoch has already shipped and cannot be dismissed or superseded.",
                    status_code=409,
                )
            locked.closed_as = closed_as
            locked.closed_at = timezone.now()
            locked.closed_by = user
        else:
            locked.closed_as = ""
            locked.closed_at = None
            locked.closed_by = None
        locked.save(update_fields=["closed_as", "closed_at", "closed_by", "updated_at"])
        if locked.closed_as != previous_closed_as:
            schedule_epoch_update(locked, event="disposition_changed")
    logger.info(
        "agent_fix_disposition_updated",
        fix_run=str(locked.id),
        closed_as=locked.closed_as or "reopened",
        by=str(getattr(user, "id", "")),
    )
    return locked


def _retry_refused(fix_run: AgentFixRun) -> HostedHarnessError:
    """Why Retry does not start this fix again, as is_retryable decided it."""
    after = " Run a new epoch from the run's Debug failures."
    if _is_verify_change(fix_run):
        message = "A verified change is not retried. Verify a new change."
    elif is_recheck(fix_run):
        message = (
            "A re-check is not retried. Start a new re-check from the original epoch."
        )
    elif is_outside_attempt(fix_run):
        message = "Your coding agent's attempt is not retried. Submit a new attempt."
    elif fix_run.state != AgentFixRun.State.FAILED:
        message = "Only a failed epoch can be retried."
    elif was_the_retry(fix_run):
        message = f"This epoch was the retry.{after}"
    else:
        message = f"This epoch was retried once already.{after}"
    return HostedHarnessError("fix_not_retryable", message, status_code=409)


def enforce_org_epoch_admission(
    organization_id: Any,
    *,
    requested_budget_usd: Decimal,
    count_queue: bool = True,
    count_monthly_runs: bool = True,
    check_rate: bool = True,
) -> None:
    """Serialize per-org Epoch admission checks and raise on quota, spend, queue, or rate refusal."""
    advisory_xact_lock(f"simulate.agent_fix.org_admission:{organization_id}")
    if blocked := org_epoch_admission_blocker(
        organization_id,
        requested_budget_usd=requested_budget_usd,
        count_queue=count_queue,
        count_monthly_runs=count_monthly_runs,
        check_rate=check_rate,
        consume_rate=check_rate,
    ):
        raise blocked


def create_fix_run(
    source_run: HostedHarnessJob,
    *,
    base_version_id: Any,
    request: dict[str, Any],
    user: Any,
    suite_version_id: Any = None,
    retried_from: AgentFixRun | None = None,
    attempt_of: AgentFixRun | None = None,
    engine_notes: dict[str, Any] | None = None,
    fix_run_id: Any = None,
    seen_models: Sequence[str] | None = None,
    notify_user_ids: Sequence[str] = (),
) -> AgentFixRun:
    """The new fix, its workflow started once it is committed; one active fix per environment.
    ``fix_run_id`` is the id when the caller stored the fix's objects before it exists."""
    environment = source_run.environment
    if environment is None:
        raise HostedHarnessError(
            "fix_source_not_a_run", "Epoch starts from a run", status_code=422
        )
    parsed = FixRequest.model_validate(request)
    agent = agent_for_version(base_version_id) or agent_for_environment(environment)
    resolved_seen = (
        list(seen_models)
        if seen_models is not None
        else (
            models_called(source_run_usage(source_run)) if parsed.allowed_models else []
        )
    )
    enforce_agent_epoch_constraints(
        agent,
        surfaces=parsed.surfaces,
        locked_paths=parsed.locked_paths,
        allowed_models=parsed.allowed_models,
        seen_models=resolved_seen,
    )
    snapshot = deepcopy(request)
    if parsed.excused_sub_goals is None and retried_from is None:
        snapshot["excused_sub_goals"] = suite_excused_sub_goals(
            source_run, base_agent_version_id=base_version_id
        )
    is_continuation = parsed.continued_from_budget_usd is not None
    is_retry = retried_from is not None and not is_continuation
    requested_budget_usd = Decimal(str(parsed.budget_usd))
    try:
        with transaction.atomic():
            advisory_xact_lock(
                f"simulate.agent_fix.org_admission:{environment.organization_id}"
            )
            if blocked := active_fix_blocker(environment):
                raise blocked
            enforce_org_epoch_admission(
                environment.organization_id,
                requested_budget_usd=requested_budget_usd,
                count_queue=True,
                count_monthly_runs=retried_from is None,
                check_rate=not is_retry,
            )
            fix_run = AgentFixRun.no_workspace_objects.create(
                **({"id": fix_run_id} if fix_run_id is not None else {}),
                organization_id=environment.organization_id,
                workspace_id=environment.workspace_id,
                environment=environment,
                source_run=source_run,
                base_agent_version_id=base_version_id,
                suite_version_id=suite_version_id,
                retried_from=retried_from,
                attempt_of=attempt_of,
                created_by=user,
                request=snapshot,
                engine_notes=engine_notes,
                notify_user_ids=dedupe_notify_user_ids(notify_user_ids),
            )
            schedule_epoch_update(fix_run, event="created")
            transaction.on_commit(lambda: _start_workflow(fix_run.id))
    except IntegrityError as exc:
        if "uniq_active_agent_fix_per_environment" not in str(exc):
            raise
        raise HostedHarnessError(
            "fix_run_active",
            "this environment already has an epoch in progress",
            status_code=409,
        ) from exc
    logger.info(
        "agent_fix_run_launched",
        fix_run=str(fix_run.id),
        environment=str(environment.id),
        retried_from=str(retried_from.id) if retried_from else None,
        attempt_of=str(attempt_of.id) if attempt_of else None,
    )
    fix_run.refresh_from_db()
    return fix_run


def _start_workflow(fix_run_id: Any, *, segment: int = 0) -> None:
    """Start the fix's workflow; a fix whose workflow cannot start ends failed at once, so
    it never holds the environment's one active fix."""
    try:
        if segment > 0:
            start_agent_fix_workflow(str(fix_run_id), segment=segment)
        else:
            start_agent_fix_workflow(str(fix_run_id))
    except Exception:
        logger.exception("agent_fix_workflow_start_failed", fix_run=str(fix_run_id))
        close_fix_run(
            fix_run_id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_dispatch_failed",
                "message": "the epoch could not be scheduled; try again",
            },
            expected_segment=segment,
        )


def request_stop(fix_run: AgentFixRun) -> AgentFixRun:
    """Ask a running fix to stop. The workflow kills the sandbox and closes the run."""
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if locked.state not in AgentFixRun.ACTIVE_STATES:
            return locked
        locked.state = AgentFixRun.State.STOPPING
        locked.save(update_fields=["state", "updated_at"])
        schedule_epoch_update(locked, event="state_changed")
        segment = resume_segment(locked)
        transaction.on_commit(lambda: _signal_stop(locked.id, segment=segment))
    return locked


def _signal_stop(fix_run_id: Any, *, segment: int = 0) -> None:
    """Tell the workflow to stop; without a workflow to tell, the fix is closed here."""
    try:
        if segment > 0:
            cancel_agent_fix_workflow(str(fix_run_id), segment=segment)
        else:
            cancel_agent_fix_workflow(str(fix_run_id))
    except Exception:
        logger.exception("agent_fix_stop_signal_failed", fix_run=str(fix_run_id))
        close_fix_run(fix_run_id, AgentFixRun.State.STOPPED, expected_segment=segment)


def _publish_org_queue_changed(organization_id: Any) -> None:
    if not acquire_epoch_queue_debounce(organization_id):
        return
    rows = list(
        AgentFixRun.no_workspace_objects.filter(
            organization_id=organization_id,
            state=AgentFixRun.State.QUEUED,
            deleted=False,
        )
        .order_by("created_at", "id")
        .values_list("id", "workspace_id", "environment_id")[:200]
    )
    if not rows:
        return
    by_workspace: dict[str | None, list[str]] = {}
    envs_by_workspace: dict[str | None, list[str]] = {}
    for run_id, workspace_id, environment_id in rows:
        key = str(workspace_id) if workspace_id is not None else None
        by_workspace.setdefault(key, []).append(str(run_id))
        if environment_id is not None:
            envs_by_workspace.setdefault(key, []).append(str(environment_id))
    for workspace_key, run_ids in by_workspace.items():
        notify_epoch_queue_changed(
            organization_id=organization_id,
            workspace_id=workspace_key,
            affected_fix_run_ids=run_ids,
            environment_ids=envs_by_workspace.get(workspace_key, ()),
            debounce=False,
        )


def schedule_org_queue_changed(organization_id: Any) -> None:
    """Schedule a debounced queue-position shift notice for an org's queued runs."""
    transaction.on_commit(
        partial(_publish_org_queue_changed, organization_id),
        robust=True,
    )


def stop_if_budget_exhausted(
    fix_run: AgentFixRun, *, expected_segment: int | None = None
) -> bool:
    """Stop running work when recorded spend reaches the Epoch's limit.

    Admission holds budget for work not billed yet. A full reservation is not
    exhaustion: use the same actual model, simulation and eval spend as the UI.
    The existing close path revokes the engine token and cancels its open runs.
    """
    current = with_spend(
        AgentFixRun.no_workspace_objects.filter(
            id=fix_run.id, state=AgentFixRun.State.RUNNING
        ).only("id", "spent_usd")
    ).first()
    if current is None:
        return False
    spent = Decimal(getattr(current, "fix_spent_usd", 0))
    budget = Decimal(str(fix_run.request["budget_usd"]))
    if spent < budget:
        return False
    close_fix_run(
        fix_run.id,
        AgentFixRun.State.OUT_OF_BUDGET,
        failure={
            "code": "fix_budget_exhausted",
            "message": "The epoch reached its budget. Raise the budget to continue.",
        },
        expected_segment=expected_segment,
    )
    return True


def close_fix_run(
    fix_run_id: Any,
    state: AgentFixRun.State,
    *,
    failure: dict[str, Any] | None = None,
    expected_segment: int | None = None,
) -> AgentFixRun:
    """Move a fix run to its ending once. The sandbox's token stops working, open
    check runs are canceled, rejected candidates are set aside (never deleted), and the
    dataset rows its variations' runs added are removed. The cleanup runs on every call,
    so a close that failed halfway finishes on the next."""
    should_signal_ended = False
    closed_segment = 0
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run_id)
        if expected_segment is not None and resume_segment(locked) != expected_segment:
            logger.info(
                "agent_fix_close_stale_segment",
                fix_run=str(locked.id),
                expected_segment=expected_segment,
                current_segment=resume_segment(locked),
            )
            return locked
        was_active = locked.state in AgentFixRun.ACTIVE_STATES
        if was_active:
            locked.state = state
            locked.failure = failure
            locked.finished_at = timezone.now()
            locked.token_hash = ""
            locked.save(
                update_fields=[
                    "state",
                    "failure",
                    "finished_at",
                    "token_hash",
                    "updated_at",
                ]
            )
            from simulate.selectors.live_epoch import (
                invalidate_live_snapshots_for_fix_run,
            )

            invalidate_live_snapshots_for_fix_run(locked.id)
            logger.info("agent_fix_run_closed", fix_run=str(locked.id), state=state)
            schedule_epoch_update(locked, event="state_changed")
            schedule_org_queue_changed(locked.organization_id)
            if not _is_verify_change(locked) and not is_recheck(locked):
                should_signal_ended = True
                closed_segment = resume_segment(locked)
                transaction.on_commit(_promote_queued_after_close)
    try:
        _cancel_open_check_runs(locked)
        _set_aside_rejected(locked)
        if locked.state not in AgentFixRun.PAUSE_STATES:
            drop_variation_rows(locked)
        # Imported here: the variations step imports this module.
        from simulate.services.agent_fix_variations import stop_writing

        stop_writing(locked)
        notify_fix_run_completed(locked.id)
    finally:
        if should_signal_ended:
            transaction.on_commit(
                partial(
                    _signal_ended_after_close,
                    locked.id,
                    segment=closed_segment,
                    state=str(state),
                ),
                robust=True,
            )
    return locked


def _signal_ended_after_close(fix_run_id: Any, *, segment: int, state: str) -> None:
    try:
        signal_agent_fix_ended(str(fix_run_id), segment=segment, state=state)
    except Exception:  # noqa: BLE001 - wake signal is fail-open; fallback watch recovers
        logger.warning(
            "agent_fix_ended_signal_failed",
            fix_run=str(fix_run_id),
            segment=segment,
            state=state,
            exc_info=True,
        )


def _promote_queued_after_close() -> None:
    # Imported here: agent_fix_sandbox imports close_fix_run.
    from simulate.services.agent_fix_sandbox import promote_queued_fix_runs

    try:
        promote_queued_fix_runs()
    except Exception:  # noqa: BLE001 - promotion failure must never break close cleanup
        logger.exception("agent_fix_close_promote_failed")


def cancel_check_run_workflow(run_id: Any, *, reason: str = "fix_ended") -> None:
    """Cancel a check run's workflow, falling back to direct gateway cancellation."""
    try:
        cancel_hosted_harness_gateway_workflow(str(run_id))
    except Exception:  # noqa: BLE001 - fall back to direct gateway cancel below
        logger.exception("agent_fix_check_run_cancel_failed", run=str(run_id))
        try:
            job = (
                HostedHarnessJob.no_workspace_objects.filter(id=run_id)
                .exclude(state__in=FINISHED_RUN_STATES)
                .first()
            )
            if job is not None:
                HostedHarnessGateway().cancel(job, reason=reason)
        except Exception:  # noqa: BLE001 - best-effort cleanup for remaining runs
            logger.exception(
                "agent_fix_check_run_gateway_cancel_failed", run=str(run_id)
            )


def _cancel_open_check_runs(fix_run: AgentFixRun) -> None:
    open_runs = HostedHarnessJob.no_workspace_objects.filter(fix_run=fix_run).exclude(
        state__in=FINISHED_RUN_STATES
    )
    for run in open_runs:
        request_cancellation(run, "fix_ended")
        cancel_check_run_workflow(run.id)


def _set_aside_rejected(fix_run: AgentFixRun) -> None:
    # A verify-change run tests an existing user-created agent version; never discard it.
    if _is_verify_change(fix_run):
        return
    kept: tuple[AgentFixCandidate.Outcome, ...] = (
        AgentFixCandidate.Outcome.FINALIST,
        AgentFixCandidate.Outcome.WINNER,
    )
    if fix_run.state in AgentFixRun.PAUSE_STATES:
        kept = (*kept, AgentFixCandidate.Outcome.PENDING)
    for candidate in fix_run.candidates.exclude(outcome__in=kept).select_related(
        "agent_version"
    ):
        # One only its must-pass check refused may still become the default on a reason.
        if overridable_regressions(candidate):
            continue
        try:
            discard_agent_version(
                candidate.agent_version, by_environment=fix_run.environment_id
            )
        except HostedHarnessError as exc:
            # Another environment holds it; it stays listed, which is harmless.
            logger.info(
                "agent_fix_candidate_kept", candidate=str(candidate.id), reason=exc.code
            )


def drop_variation_rows(fix_run: AgentFixRun) -> bool:
    """Remove the dataset rows a run of the fix's variations added, so the environment's
    dataset is as it was. Each variation is unbound too: a later run of it (a retry's)
    binds a row of its own. Only the newest fix on a private suite owns its rows: a retry
    runs the same variations, so an older fix's late close leaves them to it.

    True once nothing the fix owns is left bound. Fail open: the fix's ending stands, and
    the sweep tries again (sweep_variation_rows)."""
    variations = written_variations(fix_run.suite_version)
    if not variations:
        return True
    try:
        with transaction.atomic():
            # Lock the private suite version before checking ownership so a
            # concurrent retry cannot take over between the check and delete.
            if fix_run.suite_version_id is not None:
                HarnessSuiteVersion.no_workspace_objects.select_for_update().filter(
                    id=fix_run.suite_version_id
                ).first()
            if AgentFixRun.no_workspace_objects.filter(
                suite_version_id=fix_run.suite_version_id,
                created_at__gt=fix_run.created_at,
            ).exists():
                return True
            bound = list(
                HostedHarnessScenario._base_manager.filter(
                    job_id=fix_run.environment_id,
                    scenario_key__in=variations,
                    scenario__isnull=False,
                )
            )
            if not bound:
                return True
            now = timezone.now()
            rows = [one.dataset_row_id for one in bound if one.dataset_row_id]
            Row.all_objects.filter(id__in=rows).update(deleted=True, deleted_at=now)
            # A legacy environment gave each persona a scenario of its own, linked to
            # the run test; a grouped one's shared scenario stays.
            legacy = list(
                Scenarios.all_objects.filter(
                    id__in=[one.scenario_id for one in bound if not one.dataset_row_id]
                ).exclude(metadata__origin=GROUPED_SCENARIOS_ORIGIN)
            )
            Scenarios.all_objects.filter(id__in=[one.id for one in legacy]).update(
                deleted=True, deleted_at=now
            )
            if legacy and (run_test := fix_run.environment.run_test) is not None:
                run_test.scenarios.remove(*legacy)
            for scenario in Scenarios.all_objects.filter(
                id__in={one.scenario_id for one in bound if one.dataset_row_id}
            ).select_related("dataset"):
                dataset = scenario.dataset
                if dataset is None:
                    # A row is only ever bound with the dataset-backed scenario it is in.
                    raise HostedHarnessError(
                        "fix_variation_scenario_unbacked",
                        "a variation's scenario has no dataset",
                    )
                scenario.metadata = {
                    **(scenario.metadata or {}),
                    "persona_count": dataset.row_set.filter(deleted=False).count(),
                }
                scenario.save(update_fields=["metadata", "updated_at"])
            HostedHarnessScenario._base_manager.filter(
                id__in=[one.id for one in bound]
            ).update(scenario=None, dataset_row=None, updated_at=now)
        logger.info(
            "agent_fix_variation_rows_dropped", fix_run=str(fix_run.id), rows=len(bound)
        )
        return True
    except Exception:
        logger.exception("agent_fix_variation_rows_kept", fix_run=str(fix_run.id))
        return False


def require_shippable(candidate: AgentFixCandidate, *, override_reason: str) -> None:
    """Refuse to ship a candidate before its fix finished, or one the fix did not prove. A
    candidate only its must-pass check refused ships on the user's reason, and needs one."""
    if candidate.fix_run.state in AgentFixRun.ACTIVE_STATES:
        raise HostedHarnessError(
            "fix_run_active", "wait for the fix to finish", status_code=409
        )
    if candidate.fix_run.closed_as:
        raise HostedHarnessError(
            "fix_run_closed",
            "Reopen this epoch before shipping it.",
            status_code=409,
        )
    from simulate.selectors.agent_fix import agent_moved_on

    if agent_moved_on(candidate.fix_run):
        fix_run = candidate.fix_run
        base_ver = getattr(fix_run, "base_agent_version", None)
        base = (
            f"v{base_ver.version_number}"
            if base_ver is not None
            and getattr(base_ver, "version_number", None) is not None
            else "its base version"
        )
        env = getattr(fix_run, "environment", None)
        cur_ver = getattr(env, "agent_version", None) if env is not None else None
        now = (
            f"the agent is now v{cur_ver.version_number}"
            if cur_ver is not None
            and getattr(cur_ver, "version_number", None) is not None
            else "the environment has no default version any more"
        )
        raise HostedHarnessError(
            "fix_base_moved",
            f"The agent changed since this epoch started: the epoch was made on {base} and"
            f" {now}. Re-check this epoch against the current version before shipping.",
            status_code=409,
        )
    # A verified winner on a finished non-outside Epoch stays shippable even if a
    # later resumed segment ended stopped, failed, or with no_improvement; outside
    # attempts ship only when ready. A finalist passed its screens only and never ships.
    if candidate.outcome == AgentFixCandidate.Outcome.WINNER:
        if (
            is_outside_attempt(candidate.fix_run)
            and candidate.fix_run.state != AgentFixRun.State.READY
        ):
            raise HostedHarnessError(
                "fix_candidate_not_proven",
                "only a verified winner from a finished epoch can ship",
                status_code=422,
            )
        # Its evals read the winner's final check; it ships once they have.
        if eval_review(candidate.fix_run).grading == EvalGrading.PENDING:
            raise HostedHarnessError(
                "fix_grading_pending",
                "Platform evals are still scoring this candidate. You can ship it once"
                " they finish.",
                status_code=409,
            )
        if override_reason:
            raise HostedHarnessError(
                "fix_override_not_needed",
                "the epoch's winner ships without a reason",
                status_code=422,
            )
        return
    if (
        candidate.outcome == AgentFixCandidate.Outcome.FINALIST
        and candidate.fix_run.state in AgentFixRun.PAUSE_STATES
    ):
        message = (
            "This candidate only passed its screens before the time limit ran out."
            " Extend the time limit and continue to verify it before shipping."
            if candidate.fix_run.state == AgentFixRun.State.OUT_OF_TIME
            else "This candidate only passed its screens before the budget ran out."
            " Raise the budget and continue to verify it before shipping."
        )
        raise HostedHarnessError(
            "fix_candidate_not_proven",
            message,
            status_code=422,
        )
    if not ships_only_with_a_reason(candidate):
        raise HostedHarnessError(
            "fix_candidate_not_proven",
            "only the epoch's winner can ship; a candidate only the must-pass check"
            " refused can ship with a reason, unless it regressed a protected case",
            status_code=422,
        )
    if not override_reason:
        raise HostedHarnessError(
            "fix_override_reason_required",
            "this candidate regressed on its must-pass check: give the reason to ship it",
            status_code=422,
        )


def ships_only_with_a_reason(candidate: AgentFixCandidate) -> bool:
    """Whether the Epoch ships this candidate only on a person's reason: not its winner,
    and refused by its must-pass check alone (require_shippable)."""
    return candidate.outcome != AgentFixCandidate.Outcome.WINNER and bool(
        overridable_regressions(candidate)
    )


def _archive_tree_digest(organization_id: Any, archive_artifact_id: Any) -> str | None:
    """The content digest of an uploaded archive, from its stored metadata or by
    reading the archive when metadata has none. Returns None when the upload cannot
    be read or hashed."""
    from simulate.services.harness_versioning.archives import get_archive
    from simulate.services.hosted_harness_gateway import (
        _source_object_key,
        stored_upload_fingerprint,
    )
    from simulate.services.source_fingerprint import (
        NoFingerprint,
        archive_fingerprint,
        unpack,
    )

    digest = stored_upload_fingerprint(organization_id, archive_artifact_id)
    if digest:
        return digest
    try:
        raw = get_archive(_source_object_key(organization_id, str(archive_artifact_id)))
    except Exception:  # noqa: BLE001 - missing/unreadable upload falls back to id
        return None
    compressed_limit = getattr(
        settings, "ALK_HOSTED_SOURCE_MAX_BYTES", 256 * 1024 * 1024
    )
    if len(raw) > compressed_limit:
        return None
    unpack_limit = min(
        compressed_limit,
        getattr(settings, "ALK_HOSTED_SOURCE_UNPACK_MAX_BYTES", 64 * 1024 * 1024),
    )
    try:
        with tempfile.SpooledTemporaryFile(max_size=16 << 20) as room:
            unpack(io.BytesIO(raw), room, unpack_limit)
            return archive_fingerprint(room)
    except (NoFingerprint, OSError):
        return None


def _candidate_archive_id(candidate: AgentFixCandidate) -> str | None:
    try:
        runtime = candidate.agent_version.harness_runtime
    except HarnessAgentVersionRuntime.DoesNotExist:
        return None
    raw = (runtime.source or {}).get("archive_artifact_id")
    return str(raw) if raw else None


def _winner_is_proven_and_graded(candidate: AgentFixCandidate) -> bool:
    """Whether a WINNER candidate passes require_shippable's active-run,
    outside-attempt ready, and platform-eval grading checks."""
    if candidate.outcome != AgentFixCandidate.Outcome.WINNER:
        return False
    if candidate.fix_run.state in AgentFixRun.ACTIVE_STATES:
        return False
    if (
        is_outside_attempt(candidate.fix_run)
        and candidate.fix_run.state != AgentFixRun.State.READY
    ):
        return False
    return eval_review(candidate.fix_run).grading != EvalGrading.PENDING


def refuse_outside_the_epoch(
    *,
    organization_id: Any,
    agent_version_id: Any = None,
    archive_artifact_id: Any = None,
    source_fingerprint: str | None = None,
    agent_definition_id: Any = None,
    environment_id: Any = None,
) -> None:
    """Refuse to make the default, anywhere but its Epoch's ship route, a version that is
    an Epoch candidate the Epoch would not ship without a reason, or an upload of the
    same tree. Only the winner ships without one. A candidate only its must-pass check
    refused ships in its Epoch, on a person's reason; any other refused one never does.

    Only the organization's own Epochs are matched: uploads are stored per organization,
    so the same archive id or tree elsewhere is another upload, and its Epoch is never
    named. Digest matching scopes to the target agent/environment when provided, exempts
    rollbacks to earlier versions or an Epoch's base version, and scopes winner
    exemptions to the same environment."""
    match = Q(pk__in=[])
    fingerprint = (source_fingerprint or "").strip() or None
    target_agent_definition_id = agent_definition_id
    version_created_at = None
    if agent_version_id is not None:
        match |= Q(agent_version_id=agent_version_id)
        row = (
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=agent_version_id
            )
            .values_list(
                "source",
                "source_fingerprint",
                "agent_definition_id",
                "agent_version__created_at",
            )
            .first()
        )
        if row is not None:
            (
                source,
                runtime_fingerprint,
                runtime_definition_id,
                version_created_at,
            ) = row
            archive_artifact_id = (source or {}).get("archive_artifact_id")
            if not fingerprint:
                fingerprint = (runtime_fingerprint or "").strip() or None
            if target_agent_definition_id is None:
                target_agent_definition_id = runtime_definition_id
        else:
            archive_artifact_id = None
    elif archive_artifact_id and not fingerprint:
        fingerprint = _archive_tree_digest(organization_id, archive_artifact_id)
    if archive_artifact_id:
        match |= Q(
            agent_version__harness_runtime__source__archive_artifact_id=str(
                archive_artifact_id
            )
        )
    if fingerprint:
        fp_match = Q(agent_version__harness_runtime__source_fingerprint=fingerprint)
        if target_agent_definition_id is not None:
            fp_match &= Q(agent_version__agent_definition_id=target_agent_definition_id)
        if environment_id is not None:
            fp_match &= Q(fix_run__environment_id=environment_id)
        match |= fp_match
    candidates = list(
        AgentFixCandidate.no_workspace_objects.filter(
            match, fix_run__organization_id=organization_id
        )
        .exclude(fix_run__request__verify_change__number__isnull=False)
        .select_related("fix_run", "agent_version__harness_runtime")
        .order_by("-created_at", "-id")
    )
    if not candidates:
        return
    # A winner only exempts the same environment's tree once its Epoch has
    # finished proving it and platform eval grading is no longer pending.
    winner_envs = {
        one.fix_run.environment_id
        for one in candidates
        if _winner_is_proven_and_graded(one)
    }
    archive_id_str = str(archive_artifact_id) if archive_artifact_id else None
    blocking: list[AgentFixCandidate] = []
    for one in candidates:
        if (
            _winner_is_proven_and_graded(one)
            or one.fix_run.environment_id in winner_envs
        ):
            continue
        direct_match = (
            agent_version_id is not None and one.agent_version_id == agent_version_id
        ) or (
            archive_id_str is not None and _candidate_archive_id(one) == archive_id_str
        )
        if not direct_match and agent_version_id is not None:
            if one.fix_run.base_agent_version_id == agent_version_id:
                continue
            if version_created_at is not None and one.created_at > version_created_at:
                continue
        blocking.append(one)
    if not blocking:
        return
    candidate = next(
        (one for one in blocking if one.agent_version_id == agent_version_id),
        blocking[0],
    )
    number = AgentFixRun.no_workspace_objects.filter(
        environment_id=candidate.fix_run.environment_id,
        created_at__lte=candidate.fix_run.created_at,
    ).count()
    raise _not_outside_the_epoch(candidate, number)


def _not_outside_the_epoch(
    candidate: AgentFixCandidate, number: int
) -> HostedHarnessError:
    """The refusal for a candidate that is not its Epoch's winner, in words that say where
    the candidate is: still being checked, passed but not picked, or refused."""
    named = f"This version is Candidate {candidate_display_number(candidate)} of Epoch {number}"
    ships = ships_only_with_a_reason(candidate)
    # An Epoch that ended before checking relabels the pending candidates its report
    # never named REJECTED, with no verdict: unchecked as much as one still pending. In
    # any other ending, a rejected candidate with no verdict is the engine's refusal.
    unchecked = candidate.verdict is None and (
        candidate.outcome == AgentFixCandidate.Outcome.PENDING
        or (
            candidate.outcome == AgentFixCandidate.Outcome.REJECTED
            and candidate.fix_run.state in AgentFixRun.UNCHECKED_ENDINGS
        )
    )
    if candidate.fix_run.state in AgentFixRun.ACTIVE_STATES:
        code = "fix_candidate_still_checking"
        message = f"{named}, which is still checking it. Wait for the Epoch to finish."
    elif unchecked:
        # An Epoch that ended never finishes checking it: nothing to wait for.
        code = "fix_candidate_not_checked"
        message = (
            f"{named}, which ended before checking it, so it can't be made the default."
        )
    elif candidate.outcome == AgentFixCandidate.Outcome.WINNER:
        if eval_review(candidate.fix_run).grading == EvalGrading.PENDING:
            code = "fix_grading_pending"
            message = (
                f"{named}. Platform evals are still scoring this candidate."
                " You can make it the default once they finish."
            )
        else:
            code = "fix_candidate_not_proven"
            message = (
                f"{named}, which did not finish proven, so it can't be made"
                " the default."
            )
    elif candidate.outcome != AgentFixCandidate.Outcome.REJECTED:
        code = "fix_candidate_not_picked"
        passed = f"{named}, whose checks passed, but Epoch {number} picked another"
        message = (
            f"{passed} candidate. To make it the default, open Epoch {number} and ship"
            " it there."
            if ships
            else f"{passed} candidate, so it can't be made the default."
        )
    elif ships:
        code = "fix_candidate_needs_override"
        message = (
            f"{named}, whose checks refused it. To make it the default, open Epoch"
            f" {number} and ship it there with a reason."
        )
    else:
        code = "fix_candidate_not_shippable"
        message = f"{named}, whose checks refused it, so it can't be made the default."
    return HostedHarnessError(code, message, status_code=409)


def record_override(candidate: AgentFixCandidate, *, reason: str, user: Any) -> None:
    """Record who shipped a refused candidate and why, once: a later ship keeps the first
    reason, which a pull request already carries."""
    if not reason:
        return
    AgentFixCandidate.no_workspace_objects.filter(
        id=candidate.id, override_at__isnull=True
    ).update(override_reason=reason, override_by=user, override_at=timezone.now())
    candidate.refresh_from_db(fields=["override_reason", "override_by", "override_at"])
    logger.info(
        "agent_fix_candidate_overridden",
        candidate=str(candidate.id),
        by=str(candidate.override_by_id),
    )


def base_moved(base: str, current: str | None) -> HostedHarnessError:
    """The refusal to ship a fix whose agent changed since its base: what it proved is no
    longer what it would change. ``base`` and ``current`` name the agent then and now;
    ``current`` is None when the environment has no default version any more."""
    now = (
        f"the agent is now {current}"
        if current is not None
        else "the environment has no default version any more"
    )
    return HostedHarnessError(
        "fix_base_moved",
        f"The agent changed since this epoch started: the epoch was made on {base} and"
        f" {now}. Run the environment on the current version, then run a new epoch.",
        status_code=409,
    )


def make_candidate_default(
    candidate: AgentFixCandidate, *, user: Any, override_reason: str = ""
) -> str:
    """Make a finished fix's winner the environment's default, on the user's word; never
    over a default that moved since the fix's base, whatever the reason given.

    ``validating``: the default moves once the winner's pairing validates.
    """
    require_shippable(candidate, override_reason=override_reason)
    fix_run = candidate.fix_run
    base = f"v{fix_run.base_agent_version.version_number}"
    # The default is SET_NULL: with it deleted no agent kind matches the environment,
    # so say the base moved before agent_kind refuses the agent as not editable.
    if fix_run.environment.agent_version_id is None:
        raise base_moved(base, None)
    if _is_verify_change(fix_run):
        outcome = make_default(
            candidate.agent_version,
            fix_run.environment,
            user=user,
            expected_default_id=fix_run.base_agent_version_id,
        )
    else:
        outcome = agent_kind(fix_run.environment).make_default(candidate, user=user)
    if outcome == "environment_busy":
        raise HostedHarnessError(
            "fix_environment_busy",
            "The environment is being updated; make the version the default again when"
            " the update ends",
            status_code=409,
        )
    if outcome == "base_moved":
        current = HostedHarnessJob.no_workspace_objects.select_related(
            "agent_version"
        ).get(id=fix_run.environment_id)
        # A fresh read, outside the refused activation's lock: the message names the
        # default as it is now, which may have moved again.
        raise base_moved(
            base,
            (
                f"v{current.agent_version.version_number}"
                if current.agent_version is not None
                else None
            ),
        )
    if outcome not in ("activated", "already_default", "validating"):
        raise HostedHarnessError(
            "fix_candidate_not_activated",
            "The version could not become the environment default. Try again.",
            status_code=409,
            details={"outcome": outcome},
        )
    record_override(candidate, reason=override_reason, user=user)
    return outcome

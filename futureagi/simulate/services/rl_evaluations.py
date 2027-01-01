"""Score a trainer's checkpoint on an environment's test split, blind.

A trainer key starts an evaluation and reads back counts, a range, and (once terminal) per-task
counts keyed by an opaque task id; never a task name, transcript, or judge reason.

* ``hosted_agent`` (a Path B checkpoint): the organization's own source-built chat agent runs
  the whole test split as one hosted run, its model calls relayed to the checkpoint, each trial
  scored with the train reward rule (``rl_runs.receipt_reward``).
* ``policy_only`` (a Path A checkpoint): our worker plays each (test task, trial) as its own RL
  session, exactly as a Path A trainer plays a train task, calling the checkpoint for each turn.

Guards against a training pipeline optimising on test: always the whole split, one evaluation
per (target, checkpoint) at a time, a daily and a per-target cap, and the exposure count in
every result.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import uuid
from bisect import bisect_right
from collections import Counter, defaultdict
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from types import SimpleNamespace
from typing import Any, cast

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import (
    Count,
    Exists,
    F,
    OuterRef,
    Prefetch,
    Q,
    prefetch_related_objects,
)
from django.utils import timezone

from simulate.models import (
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessSecret,
    RlEvaluation,
    RlEvaluationTrial,
    RlTrainingRun,
)
from simulate.models.harness_versioning import HarnessLockedVersion, TaskSplit
from simulate.pydantic_schemas.agent_fix import HELD_BACK_VERIFIED_MIN
from simulate.services import rl_corpora, rl_harness, rl_runs, rl_sessions
from simulate.services.harness_environment import environment_name
from simulate.services.harness_provider import request_organization
from simulate.services.harness_versioning.locked_versions import locked_version_splits
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_ingress import public_base_url

logger = structlog.get_logger(__name__)

POLICY_ONLY = RlEvaluation.Mode.POLICY_ONLY
HOSTED_AGENT = RlEvaluation.Mode.HOSTED_AGENT
REWARD_DEFINITION = rl_runs.REWARD_DEFINITION
_LIVE_STATES = (
    RlEvaluation.State.PENDING,
    RlEvaluation.State.RUNNING,
    RlEvaluation.State.COMPLETED,
)
UNFINISHED_STATES = (RlEvaluation.State.PENDING, RlEvaluation.State.RUNNING)
_TERMINAL_STATES = (
    RlEvaluation.State.COMPLETED,
    RlEvaluation.State.FAILED,
    RlEvaluation.State.CANCELED,
)
# A hosted evaluation whose launch never finished (its process died between the commit and
# the run's start) is failed after this long, so it stops blocking a retry of its checkpoint.
_LAUNCH_GRACE = timedelta(minutes=10)
_RUN_CANCEL_REASONS = {"rl_key_revoked": "key_revoked", "rl_unlocked": "unlocked"}


def _refuse(
    code: str,
    message: str,
    status_code: int = 400,
    *,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> HostedHarnessError:
    return HostedHarnessError(
        code, message, status_code=status_code, retryable=retryable, details=details
    )


# --- what is scored --------------------------------------------------------------------------


@dataclass(frozen=True)
class _Target:
    env_name: str
    organization: Any
    workspace: Any
    lock: HarnessLockedVersion | None
    target_key: str
    test_keys: list[str]
    release: dict[str, Any]
    environment_release: Any = None
    suite_release: Any = None
    # Test keys a built sandbox said it cannot serve: ungraded without a session.
    unserved: frozenset[str] = field(default_factory=frozenset)

    @property
    def run_target_key(self) -> str:
        """The key its training runs are saved under."""
        from simulate.services.rl_training_runs import run_target_key

        return run_target_key(
            environment_id=getattr(self.lock, "environment_id", None),
            suite_release_id=getattr(self.suite_release, "id", None),
        )


def _hosted_target(
    request,
    env_name: str | None,
    *,
    harness: Mapping[str, Any] | None = None,
    lock: HarnessLockedVersion | None = None,
) -> _Target:
    if lock is None:
        lock = rl_runs._authored_lock(request, env_name)
    elif lock.unlocked_at is not None:
        raise _refuse("not_locked", "This environment has no active lock.", 409)
    environment = lock.environment
    if harness is not None:
        rl_runs._require_harness_eligible(environment)
    else:
        rl_runs._require_eligible(environment)
    return _Target(
        env_name=environment_name(environment),
        organization=environment.organization,
        workspace=environment.workspace,
        lock=lock,
        target_key=f"lock:{lock.id}",
        test_keys=sorted(locked_version_splits(lock.id).test_keys),
        release={
            "environment": {
                "name": environment_name(environment),
                "digest": lock.environment_version.hash,
            },
            "suite": {"name": lock.label, "digest": lock.suite_version.hash},
        },
    )


def held_out_gates(*, is_ready: bool) -> tuple[bool, bool]:
    """Return ``(policy_only_enabled, hosted_agent_enabled)`` for UI and API checks."""
    if is_ready:
        return True, False
    return (
        bool(settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY),
        bool(settings.RL_TEST_EVALUATION_HOSTED_AGENT),
    )


def _policy_target(
    request,
    env_name: str | None,
    *,
    lock: HarnessLockedVersion | None = None,
    suite_release: Any = None,
) -> _Target:
    if lock is not None:
        if lock.unlocked_at is not None:
            raise _refuse("not_locked", "This environment has no active lock.", 409)
        playable = rl_sessions.resolve_playable_for_lock(lock)
    elif suite_release is not None:
        playable = rl_sessions.Playable.of_release(suite_release)
    else:
        playable = rl_sessions.resolve_playable(request, env_name)
    lock = playable.lock
    if lock is not None and not settings.RL_TEST_EVALUATION_AUTHORED_POLICY_ONLY:
        raise _refuse(
            "evaluation_mode_unavailable",
            "policy_only evaluations of your organization's own environments are not"
            " enabled yet; ready environments from the catalogue can be evaluated.",
            422,
        )
    rl_sessions.require_chat_environment(lock)
    if lock is not None:
        organization = lock.environment.organization
        workspace = lock.environment.workspace
        target_key = f"lock:{lock.id}"
    else:
        from simulate.services.rl_training_runs import resolve_key_workspace

        organization = request_organization(request)
        workspace = getattr(request, "workspace", None) or resolve_key_workspace(
            getattr(request, "org_api_key", None), organization=organization
        )
        target_key = f"release:{playable.suite_release.id}"
    return _Target(
        env_name=playable.public_name,
        organization=organization,
        workspace=workspace,
        lock=lock,
        target_key=target_key,
        test_keys=list(playable.test_tasks()),
        release=dict(playable.release_record),
        environment_release=playable.environment_release if lock is None else None,
        suite_release=playable.suite_release if lock is None else None,
        unserved=frozenset(playable.unserved),
    )


# --- POST /rl/v1/evaluations -----------------------------------------------------------------


def _require_run_kind(training_run, mode: str) -> None:
    """Refuse an evaluation of the other kind as a run's held-out test."""
    if training_run is not None and (training_run.trains == "agent") != (
        mode == HOSTED_AGENT
    ):
        raise _refuse(
            "training_run_kind_mismatch",
            f"Training run '{training_run.name}' trains {training_run.trains}; a {mode}"
            " evaluation is not its held-out test.",
            409,
        )


def _digest(
    body: Mapping[str, Any], target_key: str = "", workspace_id: Any = None
) -> str:
    """The request as a fingerprint: the same body gives the same digest, and the key is in it
    only as its own hash."""
    policy = dict(body.get("policy") or {})
    if "api_key" in policy:
        policy["api_key"] = hashlib.sha256(str(policy["api_key"]).encode()).hexdigest()
    canonical = json.dumps(
        {
            **body,
            "policy": policy,
            "target_key": target_key,
            "workspace_id": str(workspace_id) if workspace_id is not None else None,
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(canonical.encode()).hexdigest()


def _exposed(queryset):
    """The evaluations that put the test split in front of a checkpoint, or are about to: started,
    or starting now. A launch that failed before it started did not."""
    return queryset.filter(
        Q(started_at__isnull=False) | Q(state=RlEvaluation.State.PENDING)
    )


# Ungraded codes that say the trainer's side took part: its checkpoint answered badly or not at
# all, a judge graded nothing, or its credits ran out.
_TRAINER_SIDE_CODES = [
    "checkpoint_unreachable",
    "checkpoint_timeout",
    "checkpoint_refused",
    "checkpoint_bad_output",
    "checkpoint_busy",
    "checkpoint_unreadable",
    "checkpoint_vision_unsupported",
    "policy_not_called",
    "not_graded",
    "no_score",
    "inconclusive",
    "out_of_credits",
]


def _counted(queryset):
    """The evaluations that use up a place under the caps: every one exposed, except one that
    failed on the platform's side before any checkpoint saw a test prompt (no trial graded or
    coverage shortfall from platform failures, no code that names the trainer's side, and no
    trial with ``checkpoint_asked_at`` set), an ``isolation_outage`` or ``release_removed``
    with no trainer-side codes (both withhold ``pass_rate`` and ``pass_rate_wilson_95`` as
    ``None`` while still returning ``graded``, ``passed``, and ``failed`` counts), a preflight
    ``checkpoint_busy`` before any prompt was sent, or a ``policy_only`` evaluation that failed
    before any trial started. Those give their place back; they still count in
    ``test_exposures``."""
    min_coverage = int(settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT)
    insufficient_coverage = Q(graded=0) | (
        ~Q(stop_reason="evaluation_timeout")
        & Q(graded__lt=F("total") * (min_coverage / 100.0))
    )
    from simulate.models import RlEvaluationTrial

    # Once the checkpoint was sent a test prompt it has seen the test split, so the place is
    # kept whatever failed afterwards: no output it sends can buy a free re-run.
    checkpoint_asked = RlEvaluationTrial.no_workspace_objects.filter(
        evaluation_id=OuterRef("pk"), checkpoint_asked_at__isnull=False
    )
    platform_failed = (
        Q(state=RlEvaluation.State.FAILED)
        & insufficient_coverage
        & ~Q(ungraded_by__has_any_keys=_TRAINER_SIDE_CODES)
        & ~Q(stop_reason__in=[*_TRAINER_SIDE_CODES, "out_of_credits"])
        & ~Exists(checkpoint_asked)
    )
    # A policy_only evaluation that timed out before any trial started (the org's test places were
    # full, or admissions were closed): its checkpoint saw nothing, so the place comes back.
    started_trial = RlEvaluationTrial.no_workspace_objects.filter(
        evaluation_id=OuterRef("pk")
    ).filter(
        Q(claimed_at__isnull=False)
        | Q(attempts__gt=0)
        | Q(session__isnull=False)
        | Q(checkpoint_asked_at__isnull=False)
    )
    never_played = Q(
        state=RlEvaluation.State.FAILED, mode=RlEvaluation.Mode.POLICY_ONLY
    ) & ~Exists(started_trial)
    from simulate.services.hosted_sandbox import SANDBOX_ISOLATION_UNAVAILABLE

    isolation_outage = Q(
        state=RlEvaluation.State.FAILED,
        stop_reason=SANDBOX_ISOLATION_UNAVAILABLE,
    ) & ~Q(ungraded_by__has_any_keys=_TRAINER_SIDE_CODES)
    release_removed = Q(
        state=RlEvaluation.State.CANCELED,
        stop_reason="release_removed",
    ) & ~Q(ungraded_by__has_any_keys=_TRAINER_SIDE_CODES)
    # A preflight 429 that spent its wait budget never reached _ask, so the checkpoint saw no
    # test prompt and the evaluation gives its place back.
    unasked_busy = Q(
        state=RlEvaluation.State.FAILED, stop_reason="checkpoint_busy"
    ) & ~Exists(checkpoint_asked)
    return (
        _exposed(queryset)
        .exclude(platform_failed)
        .exclude(never_played)
        .exclude(isolation_outage)
        .exclude(release_removed)
        .exclude(unasked_busy)
    )


def _require_caps(organization, target_key: str) -> None:
    now = timezone.now()
    in_org = _counted(
        RlEvaluation.no_workspace_objects.filter(organization=organization)
    )
    today = list(
        in_org.filter(created_at__gte=now - timedelta(days=1))
        .order_by("created_at")
        .values_list("created_at", flat=True)
    )
    daily = int(settings.RL_TEST_EVALUATIONS_PER_DAY)
    if len(today) >= daily:
        retry_after = max(1, int((today[0] + timedelta(days=1) - now).total_seconds()))
        raise _refuse(
            "evaluation_daily_cap",
            f"Your organization has started {daily} test evaluations in the last 24 hours;"
            " start another later.",
            429,
            retryable=True,
            details={"retry_after": retry_after},
        )
    per_target = int(settings.RL_TEST_EVALUATIONS_PER_TARGET)
    if in_org.filter(target_key=target_key).count() >= per_target:
        raise _refuse(
            "evaluation_target_cap",
            f"This environment's test split has been evaluated {per_target} times by your"
            " organization, the most allowed.",
            429,
        )


def start_evaluation(
    body: Mapping[str, Any],
    *,
    organization,
    workspace,
    api_key,
    started_by=None,
    training_run=None,
    source_run=None,
    auto_started: bool = False,
    idempotency_key: str | None = None,
    env_name: str | None = None,
    lock: HarnessLockedVersion | None = None,
    suite_release: Any = None,
    request=None,
) -> tuple[RlEvaluation, bool]:
    """Start a blind test evaluation, or return the one this request repeats. ``body`` is the
    request serializer's validated data. Returns (evaluation, created)."""
    rl_sessions.require_admissions_open()
    mode = body["mode"]
    if mode == HOSTED_AGENT and not settings.RL_TEST_EVALUATION_HOSTED_AGENT:
        raise _refuse(
            "evaluation_mode_unavailable",
            "hosted_agent evaluations are not enabled yet; use policy_only.",
            422,
        )
    harness = body.get("harness")
    if harness is not None and mode != HOSTED_AGENT:
        raise _refuse(
            "harness_requires_hosted_agent",
            "harness is only supported when mode is 'hosted_agent'.",
        )
    policy = body["policy"]
    base_url, policy_api_key, *_ = rl_runs._policy(policy)
    model = str(policy.get("model") or "").strip()
    if mode == POLICY_ONLY and not model:
        raise _refuse(
            "policy_model_required",
            "policy.model is required for policy_only: the model name your endpoint serves.",
        )
    if mode == HOSTED_AGENT and model and harness is None:
        raise _refuse(
            "policy_model_not_used",
            "policy.model is not used for hosted_agent: your agent names its own model.",
        )
    if mode == HOSTED_AGENT and body.get("agent_prompt"):
        raise _refuse(
            "agent_prompt_not_used",
            "agent_prompt is for policy_only; a hosted agent uses its own prompt.",
        )
    resolved_env_name = env_name or body.get("env_name")
    if resolved_env_name is None and request is not None:
        resolved_env_name = request.headers.get("X-Deployment")
    target_request = (
        request
        if request is not None
        else SimpleNamespace(
            organization=organization,
            workspace=workspace,
            org_api_key=api_key,
            user=started_by,
            headers={},
        )
    )
    # A run finish or the run page resolved: its kind is refused before its environment is.
    _require_run_kind(training_run, mode)
    if mode == HOSTED_AGENT:
        target = _hosted_target(
            target_request, resolved_env_name, harness=harness, lock=lock
        )
    else:
        target = _policy_target(
            target_request,
            resolved_env_name,
            lock=lock,
            suite_release=suite_release,
        )
    run_name = body.get("training_run")
    if training_run is None and run_name:
        from simulate.services.rl_training_runs import training_run_of

        # Looked up on the resolved target, so both modes find the run on its environment.
        training_run = training_run_of(
            target_request, run_name, target_key=target.run_target_key
        )
        _require_run_kind(training_run, mode)
    if not target.test_keys:
        raise _refuse(
            "evaluation_no_test_tasks",
            "This environment's lock has no test tasks to evaluate on.",
            409,
        )
    harnesses = (
        sorted(str(name) for name in harness["names"]) if harness is not None else []
    )
    trials = int(body["trials"])
    effective_trials = trials * len(harnesses) if harnesses else trials
    limit = int(settings.HARNESS_MAX_EXECUTIONS_PER_RUN)
    if len(target.test_keys) * effective_trials > limit:
        raise _refuse(
            "evaluation_too_large",
            f"test tasks x trials must not exceed {limit}; ask for fewer trials.",
        )
    # Checked before anything is written, so a hosted_agent evaluation never commits without one.
    hosted_lock = target.lock if mode == HOSTED_AGENT else None
    if mode == HOSTED_AGENT and hosted_lock is None:
        raise _refuse(
            "environment_not_found",
            "A locked environment is required.",
            404,
        )
    if target.suite_release is not None:
        rl_corpora.require_corpus_source(target.suite_release, target.organization)
    rl_sessions.require_rl_usage(target.lock, target.organization.id)
    platform_base_url: str | None = None
    if hosted_lock is not None:
        platform_base_url = public_base_url(request, error_status=503)

    from simulate.services.harness_agent_versions import advisory_xact_lock

    effective_workspace = (
        target.workspace if target.workspace is not None else workspace
    )
    digest = _digest(body, target.target_key, getattr(effective_workspace, "id", None))
    with transaction.atomic():
        # Lock the training run row BEFORE the organization advisory lock so every
        # caller (finish_training_run, start_evaluation, delete_run, delete_workspace_runs)
        # acquires RlTrainingRun -> rl-test-eval-org in the same order.
        if training_run is not None:
            locked_run = (
                RlTrainingRun.no_workspace_objects.select_for_update()
                .filter(id=training_run.id, deleted=False)
                .first()
            )
            if locked_run is None:
                raise _refuse(
                    "training_run_not_found",
                    f"No training run named '{training_run.name}'.",
                    404,
                )
            training_run = locked_run
        # One lock per organization covers idempotency, dedupe and both caps.
        advisory_xact_lock(f"rl-test-eval-org:{target.organization.id}")
        evaluations = RlEvaluation.no_workspace_objects.filter(
            organization=target.organization
        )
        if idempotency_key:
            repeat = evaluations.filter(idempotency_key=idempotency_key).first()
            if repeat is not None:
                if repeat.request_digest != digest:
                    raise _refuse(
                        "idempotency_key_reused",
                        "This Idempotency-Key was used for a different request.",
                        409,
                    )
                return repeat, False
        # Natural dedupe compares harnesses too so evaluating another harness set does not
        # return a prior evaluation; lifetime caps still key on target_key alone.
        repeats = evaluations.filter(
            target_key=target.target_key,
            checkpoint_id=body["checkpoint_id"],
            harnesses=harnesses,
            state__in=_LIVE_STATES,
        )
        # A run gets its own evaluation; a call for no run takes any, as before.
        if training_run is not None:
            repeats = repeats.filter(training_run=training_run)
        elif source_run is not None:
            repeats = repeats.filter(source_run=source_run)
        existing = (
            rl_sessions.rl_scope(
                target_request, repeats, "locked_version__environment_id"
            )
            .order_by("-created_at")
            .first()
        )
        if existing is not None:
            return existing, False
        _require_caps(target.organization, target.target_key)
        secret = HostedHarnessSecret.no_workspace_objects.create(
            organization=target.organization,
            name=f"{rl_runs._POLICY_SECRET_PREFIX}{uuid.uuid4()}",
            encrypted_value=policy_api_key,
        )
        evaluation = RlEvaluation.no_workspace_objects.create(
            organization=target.organization,
            workspace=effective_workspace,
            mode=mode,
            checkpoint_id=body["checkpoint_id"],
            env_name=target.env_name,
            locked_version=target.lock,
            environment_release=target.environment_release,
            suite_release=target.suite_release,
            target_key=target.target_key,
            api_key=api_key,
            started_by=started_by,
            training_run=training_run,
            source_run=source_run,
            auto_started=auto_started,
            harnesses=harnesses,
            policy_base_url=base_url,
            policy_model=model,
            policy_secret=secret.name,
            agent_prompt=str(body.get("agent_prompt") or ""),
            trials=trials,
            test_tasks=len(target.test_keys),
            total=len(target.test_keys) * effective_trials,
            idempotency_key=idempotency_key or "",
            request_digest=digest,
            release=target.release,
        )
        if mode == POLICY_ONLY:
            from simulate.services.rl_test_trials import begin

            begin(evaluation, target.test_keys, target.unserved)
    if hosted_lock is not None:
        _launch_hosted(
            request,
            evaluation,
            hosted_lock,
            endpoint_base_url=platform_base_url,
            harness=harness,
        )
    return evaluation, True


# --- hosted_agent ----------------------------------------------------------------------------


def _forget_key(evaluation: RlEvaluation) -> None:
    if evaluation.policy_secret:
        rl_runs._forget_policy_key(evaluation.organization_id, evaluation.policy_secret)
        evaluation.policy_secret = ""


def _fail_launch(evaluation: RlEvaluation) -> None:
    _forget_key(evaluation)
    evaluation.state = RlEvaluation.State.FAILED
    evaluation.stop_reason = "launch_failed"
    evaluation.ended_at = timezone.now()
    evaluation.save(update_fields=["policy_secret", "state", "stop_reason", "ended_at"])


def _launch_hosted(
    request,
    evaluation: RlEvaluation,
    lock: HarnessLockedVersion,
    *,
    endpoint_base_url: str | None = None,
    harness: Mapping[str, Any] | None = None,
) -> None:
    """Start one hosted run of the lock's whole test split whose agent calls the checkpoint.
    Any refusal fails the evaluation, deletes its key and reaches the caller as it came."""
    from simulate.services.hosted_harness import (
        VersionPicks,
        create_selected_harness_run,
        fail_unscheduled_run,
    )
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    key_id = (
        str(evaluation.api_key_id)
        if evaluation.api_key_id
        else (rl_runs._key_id(request) if request is not None else None)
    )
    run = None
    try:
        base_url = (
            endpoint_base_url
            if endpoint_base_url is not None
            else public_base_url(request, error_status=503)
        )
        harnesses = list(getattr(evaluation, "harnesses", None) or [])
        run_trials = (
            evaluation.trials * len(harnesses) if harnesses else evaluation.trials
        )
        policy_endpoint: dict[str, Any] = {
            "base_url": evaluation.policy_base_url,
            "secret": evaluation.policy_secret,
        }
        if evaluation.policy_model:
            policy_endpoint["model"] = evaluation.policy_model
        extra_metadata: dict[str, Any] = {
            "policy_endpoint": policy_endpoint,
            "rl_api_key_id": key_id,
            "rl_test_eval": str(evaluation.id),
        }
        if harnesses:
            test_keys = sorted(locked_version_splits(lock.id).test_keys)
            eval_assignments = rl_harness.evaluation_assignments(
                test_keys, harnesses, evaluation.trials
            )
            harness_spec = (
                dict(harness) if isinstance(harness, Mapping) else {"names": harnesses}
            )
            harness_spec["names"] = harnesses
            extra_metadata["cli_harness"] = rl_harness.build_cli_harness_metadata(
                harness_spec, eval_assignments
            )
        run, _ = create_selected_harness_run(
            lock.environment,
            # Empty with a split: every scenario of the split the run can play.
            scenario_keys=[],
            split=TaskSplit.TEST,
            trials=run_trials,
            max_trials=20,
            idempotency_key=f"rl-test-eval:{evaluation.id}",
            picks=VersionPicks(
                agent_version_id=lock.agent_version_id,
                environment_version_id=lock.environment_version_id,
                suite_version_id=lock.suite_version_id,
            ),
            extra_metadata=extra_metadata,
            apply_policy=True,
        )
        retry = run.payload["retry"]
        try:
            start_hosted_harness_gateway_workflow(
                str(run.id),
                base_url,
                retry["max_infrastructure_attempts"],
                retry["initial_backoff_seconds"],
                retry["max_backoff_seconds"],
            )
        except Exception as exc:
            fail_unscheduled_run(run)
            raise _refuse(
                "scheduler_unavailable",
                "The evaluation could not be scheduled; start it again.",
                503,
            ) from exc
    except Exception:
        _fail_launch(evaluation)
        raise
    evaluation.run = run
    evaluation.state = RlEvaluation.State.RUNNING
    evaluation.started_at = timezone.now()
    evaluation.save(update_fields=["run", "state", "started_at"])


def _record_auto_held_out_error(run: HostedHarnessJob, message: str) -> None:
    payload = dict(run.payload or {})
    metadata = dict(payload.get("metadata") or {})
    metadata["auto_held_out_error"] = message
    payload["metadata"] = metadata
    HostedHarnessJob.no_workspace_objects.filter(id=run.id).update(payload=payload)


def start_hosted_auto_evaluation(run: HostedHarnessJob) -> RlEvaluation | None:
    """Start a blind ``hosted_agent`` evaluation when a hosted-agent train run reaches a
    terminal state, reusing the run's policy key and recording the run's starting API key."""
    if not settings.RL_TEST_EVALUATION_HOSTED_AGENT:
        return None
    metadata = (run.payload or {}).get("metadata") or {}
    # Multi-harness training steps run per-step; auto-starting held-out would exhaust caps.
    if metadata.get("cli_harness"):
        return None
    endpoint = metadata.get("policy_endpoint")
    if run.state != HostedHarnessJob.State.COMPLETED:
        return None
    if run.split != TaskSplit.TRAIN or not isinstance(endpoint, Mapping):
        return None
    base_url = str(endpoint.get("base_url") or "").strip()
    secret_name = str(endpoint.get("secret") or "").strip()
    if not base_url or not secret_name:
        return None

    from simulate.services.hosted_harness import (
        RL_KEY_REVOKED_CANCEL_REASON,
        RL_UNLOCKED_CANCEL_REASON,
    )

    if run.cancel_reason in (RL_KEY_REVOKED_CANCEL_REASON, RL_UNLOCKED_CANCEL_REASON):
        return None
    lock = run.locked_version
    if lock is None or lock.unlocked_at is not None:
        return None
    environment = lock.environment
    try:
        rl_runs._require_eligible(environment)
    except HostedHarnessError:
        return None
    test_keys = sorted(locked_version_splits(lock.id).test_keys)
    if not test_keys:
        return None

    from accounts.models.user import OrgApiKey
    from simulate.services.harness_agent_versions import advisory_xact_lock

    key_id = metadata.get("rl_api_key_id")
    api_key = None
    if key_id:
        api_key = OrgApiKey.no_workspace_objects.filter(
            Q(expires_at__isnull=True) | Q(expires_at__gt=timezone.now()),
            id=key_id,
            organization=environment.organization,
            enabled=True,
            deleted=False,
        ).first()
        if api_key is None:
            _record_auto_held_out_error(
                run, "The training API key is missing, revoked, or expired."
            )
            return None

    source_secret = HostedHarnessSecret.no_workspace_objects.filter(
        organization=environment.organization, name=secret_name
    ).first()
    if source_secret is None:
        return None

    checkpoint_id = (
        str(metadata.get("checkpoint") or "").strip() or f"run-{str(run.id)[:8]}"
    )[:128]
    trials = max(1, int(metadata.get("trials") or 1))
    limit = int(settings.HARNESS_MAX_EXECUTIONS_PER_RUN)
    if len(test_keys) * trials > limit:
        if len(test_keys) > limit:
            return None
        trials = max(1, limit // len(test_keys))

    idempotency_key = f"rl-auto-eval:{run.id}"
    target_key = f"lock:{lock.id}"
    training_run_obj = None
    raw_tr_id = metadata.get("training_run_id")
    if raw_tr_id:
        try:
            tr_uuid = uuid.UUID(str(raw_tr_id))
        except (TypeError, ValueError):
            tr_uuid = None
        if tr_uuid is not None:
            from simulate.models import RlTrainingRun

            training_run_obj = RlTrainingRun.all_objects.filter(
                id=tr_uuid, organization=environment.organization
            ).first()
            # A result for a deleted run would show as one that belongs to no run.
            if training_run_obj is not None and training_run_obj.deleted:
                _record_auto_held_out_error(run, "The training run was deleted.")
                return None
    env_name = environment_name(environment)
    release = {
        "environment": {
            "name": env_name,
            "digest": lock.environment_version.hash,
        },
        "suite": {"name": lock.label, "digest": lock.suite_version.hash},
    }
    digest = _digest(
        {
            "mode": HOSTED_AGENT,
            "checkpoint_id": checkpoint_id,
            "trials": trials,
            "policy": {"base_url": base_url},
        },
        target_key,
        getattr(environment.workspace, "id", None),
    )

    with transaction.atomic():
        if training_run_obj is not None:
            locked_run = (
                RlTrainingRun._base_manager.select_for_update()
                .filter(id=training_run_obj.id, organization=environment.organization)
                .first()
            )
            if locked_run is None or locked_run.deleted:
                _record_auto_held_out_error(run, "The training run was deleted.")
                return None
            training_run_obj = locked_run
        advisory_xact_lock(f"rl-test-eval-org:{environment.organization_id}")
        existing = RlEvaluation.no_workspace_objects.filter(
            organization=environment.organization, idempotency_key=idempotency_key
        ).first()
        if existing is not None:
            return existing
        try:
            _require_caps(environment.organization, target_key)
        except HostedHarnessError as exc:
            message = (
                "held-out not started: daily limit reached"
                if exc.code == "evaluation_daily_cap"
                else exc.message
            )
            _record_auto_held_out_error(run, message)
            logger.info(
                "rl_hosted_auto_eval_skipped_cap",
                run_id=str(run.id),
                code=exc.code,
            )
            return None
        evaluation = RlEvaluation.no_workspace_objects.create(
            organization=environment.organization,
            workspace=environment.workspace,
            mode=HOSTED_AGENT,
            checkpoint_id=checkpoint_id,
            env_name=env_name,
            locked_version=lock,
            target_key=target_key,
            api_key=api_key,
            training_run=training_run_obj,
            source_run=run,
            auto_started=True,
            policy_base_url=base_url,
            policy_model="",
            policy_secret=secret_name,
            agent_prompt="",
            trials=trials,
            test_tasks=len(test_keys),
            total=len(test_keys) * trials,
            idempotency_key=idempotency_key,
            request_digest=digest,
            release=release,
        )

    def _launch() -> None:
        try:
            _launch_hosted(None, evaluation, lock)
        except Exception:  # noqa: BLE001 - _launch_hosted already marks FAILED on error
            logger.exception(
                "rl_hosted_auto_eval_launch_failed",
                run_id=str(run.id),
                evaluation_id=str(evaluation.id),
            )

    transaction.on_commit(_launch)
    return evaluation


@dataclass
class TaskCounts:
    passed: int = 0
    failed: int = 0
    ungraded: int = 0

    def add(self, reward: float | None) -> None:
        if reward is None:
            self.ungraded += 1
        elif reward >= 1.0:
            self.passed += 1
        else:
            self.failed += 1

    def as_dict(self, task_id: str) -> dict[str, int | str]:
        return {
            "task_id": task_id,
            "trials": self.passed + self.failed + self.ungraded,
            "passed": self.passed,
            "failed": self.failed,
            "ungraded": self.ungraded,
        }


def _opaque_task_id(evaluation: RlEvaluation, task_key: str) -> str:
    """Stable opaque identifier for a test task within the same evaluation target."""
    secret = str(settings.SECRET_KEY).encode()
    msg = f"{evaluation.target_key}:{task_key}".encode()
    return hmac.new(secret, msg, hashlib.sha256).hexdigest()[:24]


@dataclass
class Counts:
    graded: int = 0
    passed: int = 0
    failed: int = 0
    reward_sum: float = 0.0
    reward_count: int = 0
    ungraded_by: Counter = field(default_factory=Counter)
    per_task: dict[str, TaskCounts] = field(default_factory=dict)
    harness_episodes: list[dict[str, Any]] = field(default_factory=list)

    def add(
        self,
        reward: float | None,
        code: str | None,
        *,
        task_key: str | None = None,
        harness: str | None = None,
        tool_calls: int | None = None,
    ) -> None:
        if task_key is not None:
            self.per_task.setdefault(task_key, TaskCounts()).add(reward)
        if harness is not None:
            self.harness_episodes.append(
                {
                    "harness": harness,
                    "reward": reward,
                    "tool_calls": tool_calls,
                }
            )
        if reward is None:
            self.ungraded_by[code or "not_graded"] += 1
            return
        self.graded += 1
        self.reward_count += 1
        self.reward_sum += float(reward)
        if reward >= 1.0:
            self.passed += 1
        else:
            self.failed += 1


def _assigned_harness(
    run: HostedHarnessJob | None, task_key: str, trial_index: int
) -> str | None:
    if run is None:
        return None
    cli_meta = ((run.payload or {}).get("metadata") or {}).get("cli_harness")
    if not isinstance(cli_meta, Mapping):
        return None
    assigned = (cli_meta.get("assignments") or {}).get(task_key)
    if isinstance(assigned, list) and 1 <= trial_index <= len(assigned):
        name = str(assigned[trial_index - 1] or "").strip()
        return name or None
    return None


def _hosted_counts(
    evaluation: RlEvaluation,
    *,
    test_keys_cache: dict[uuid.UUID, set[str]] | None = None,
) -> Counts:
    """Each trial of the evaluation's run, scored with the train reward rule. A task the run
    could not play counts as ungraded ``task_unservable``, so the total stays the split's."""
    from simulate.services.hosted_harness import (
        PLATFORM_FAILURE_DOMAINS,
        TERMINAL_JOB_STATES,
    )

    def _lock_test_keys(lock_id: uuid.UUID) -> set[str]:
        if test_keys_cache is not None and lock_id in test_keys_cache:
            return test_keys_cache[lock_id]
        keys = set(locked_version_splits(lock_id).test_keys)
        if test_keys_cache is not None:
            test_keys_cache[lock_id] = keys
        return keys

    counts = Counts()
    harnesses = list(getattr(evaluation, "harnesses", None) or [])
    per_task_trials = (
        evaluation.trials * len(harnesses) if harnesses else evaluation.trials
    )
    run = evaluation.run
    if run is None:
        if (
            evaluation.state in _TERMINAL_STATES
            and evaluation.locked_version_id is not None
        ):
            for task_key in sorted(_lock_test_keys(evaluation.locked_version_id)):
                counts.per_task[task_key] = TaskCounts(ungraded=per_task_trials)
                for h_name in harnesses:
                    for _ in range(evaluation.trials):
                        counts.harness_episodes.append(
                            {"harness": h_name, "reward": None, "tool_calls": None}
                        )
        return counts
    live = run.state not in TERMINAL_JOB_STATES
    played: set[str] = set()
    prefetched = getattr(run, "_prefetched_objects_cache", {})
    executions = (
        run.scenario_executions.all()
        if "scenario_executions" in prefetched
        else run.scenario_executions.select_related(
            "source_scenario", "receipt", "call_execution"
        )
    )
    for execution in executions:
        task_key = execution.source_scenario.scenario_key
        played.add(task_key)
        receipt = getattr(execution, "receipt", None)
        assigned_h = _assigned_harness(run, task_key, execution.trial_index)
        if receipt is None:
            if not live:
                counts.add(
                    None,
                    "canceled"
                    if run.state == HostedHarnessJob.State.CANCELED
                    else "not_graded",
                    task_key=task_key,
                    harness=assigned_h,
                )
            continue
        body = receipt.body or {}
        failure = body.get("failure") or {}
        if failure.get("domain") in PLATFORM_FAILURE_DOMAINS:
            if not live:
                counts.add(
                    None,
                    "sandbox_failed",
                    task_key=task_key,
                    harness=assigned_h,
                )
            # While live, the platform lost this attempt and the run will play it again.
            continue
        call_metadata = getattr(
            getattr(execution, "call_execution", None), "call_metadata", None
        )
        value, code = rl_runs.receipt_reward(
            receipt, run=run, call_metadata=call_metadata
        )
        reported_h, tool_calls, _ = rl_harness.episode_harness_info(body)
        counts.add(
            value,
            code,
            task_key=task_key,
            harness=assigned_h or reported_h,
            tool_calls=tool_calls,
        )
    if played or not live:
        left_out = max(0, evaluation.test_tasks - len(played)) * per_task_trials
        if left_out:
            counts.ungraded_by["task_unservable"] += left_out
    if (
        not live or evaluation.state in _TERMINAL_STATES
    ) and evaluation.locked_version_id is not None:
        test_keys = _lock_test_keys(evaluation.locked_version_id)
        for unplayed_key in sorted(test_keys - played):
            counts.per_task.setdefault(
                unplayed_key, TaskCounts()
            ).ungraded += per_task_trials
            for h_name in harnesses:
                for _ in range(evaluation.trials):
                    counts.harness_episodes.append(
                        {"harness": h_name, "reward": None, "tool_calls": None}
                    )
    return counts


def _finalize(
    evaluation: RlEvaluation, state: str, counts: Counts, stop_reason: str = ""
) -> None:
    """Write the final counts and state once, and delete the checkpoint's stored key."""
    if evaluation.state in _TERMINAL_STATES:
        return
    _forget_key(evaluation)
    evaluation.state = state
    evaluation.stop_reason = stop_reason
    evaluation.graded = counts.graded
    evaluation.passed = counts.passed
    evaluation.failed = counts.failed
    evaluation.ungraded_by = dict(counts.ungraded_by)
    evaluation.ended_at = timezone.now()
    evaluation.save(
        update_fields=[
            "policy_secret",
            "state",
            "stop_reason",
            "graded",
            "passed",
            "failed",
            "ungraded_by",
            "ended_at",
        ]
    )


def finalize_finished(evaluation: RlEvaluation, counts: Counts) -> None:
    """Finalize a finished evaluation as FAILED when 0 graded or when a coverage shortfall
    comes from platform codes (avoiding COMPLETED lockout and refunding caps for
    platform-only failures), otherwise COMPLETED."""
    if counts.graded == 0:
        stop_reason = (
            max(counts.ungraded_by, key=counts.ungraded_by.__getitem__)
            if counts.ungraded_by
            else "sandbox_failed"
        )
        _finalize(evaluation, RlEvaluation.State.FAILED, counts, stop_reason)
        return
    min_coverage = int(settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT)
    coverage_too_low = counts.graded * 100 < evaluation.total * min_coverage
    platform_codes = {
        code: n
        for code, n in counts.ungraded_by.items()
        if code not in _TRAINER_SIDE_CODES
    }
    platform_ungraded = sum(platform_codes.values())
    if (
        coverage_too_low
        and platform_codes
        and (counts.graded + platform_ungraded) * 100 >= evaluation.total * min_coverage
    ):
        stop_reason = max(platform_codes, key=platform_codes.__getitem__)
        _finalize(evaluation, RlEvaluation.State.FAILED, counts, stop_reason)
        return
    _finalize(evaluation, RlEvaluation.State.COMPLETED, counts)


def _advance_hosted(evaluation: RlEvaluation) -> None:
    from simulate.services.hosted_harness import TERMINAL_JOB_STATES

    if evaluation.state == RlEvaluation.State.PENDING:
        if (
            evaluation.run_id is None
            and evaluation.created_at < timezone.now() - _LAUNCH_GRACE
        ):
            _fail_launch(evaluation)
        return
    run = evaluation.run
    if run is None:
        _finalize(evaluation, RlEvaluation.State.FAILED, Counts(), "run_failed")
        return
    if run.state not in TERMINAL_JOB_STATES:
        return
    counts = _hosted_counts(evaluation)
    if run.state == HostedHarnessJob.State.COMPLETED:
        finalize_finished(evaluation, counts)
    elif run.state == HostedHarnessJob.State.CANCELED:
        _finalize(
            evaluation,
            RlEvaluation.State.CANCELED,
            counts,
            _RUN_CANCEL_REASONS.get(run.cancel_reason or "", "canceled"),
        )
    else:
        _finalize(evaluation, RlEvaluation.State.FAILED, counts, "run_failed")


# --- moving evaluations along ----------------------------------------------------------------


def advance_one(evaluation_id) -> None:
    """Move one evaluation along. Rows another advance holds are skipped; the next tick takes
    them."""
    with transaction.atomic():
        evaluation = (
            RlEvaluation.no_workspace_objects.select_for_update(skip_locked=True)
            .filter(
                id=evaluation_id,
                state__in=(RlEvaluation.State.PENDING, RlEvaluation.State.RUNNING),
            )
            .first()
        )
        if evaluation is None:
            return
        if evaluation.mode == HOSTED_AGENT:
            _advance_hosted(evaluation)
        else:
            from simulate.services.rl_test_trials import advance

            advance(evaluation)


def advance_all(limit: int = 200) -> dict[str, int]:
    ids = list(
        RlEvaluation.no_workspace_objects.filter(
            state__in=(RlEvaluation.State.PENDING, RlEvaluation.State.RUNNING)
        )
        .order_by("created_at")
        .values_list("id", flat=True)[:limit]
    )
    for evaluation_id in ids:
        try:
            advance_one(evaluation_id)
        except Exception:
            logger.exception(
                "rl_test_evaluation_advance_failed", evaluation_id=str(evaluation_id)
            )
    return {"evaluations": len(ids)}


# --- GET /rl/v1/evaluations/<id> -------------------------------------------------------------


def evaluation_of(request, evaluation_id: str) -> RlEvaluation:
    """The caller's evaluation; any other, or a malformed id, is a 404 with no task in it."""
    try:
        key = uuid.UUID(str(evaluation_id))
    except ValueError:
        key = None
    evaluation = (
        rl_sessions.rl_scope(
            request,
            RlEvaluation.no_workspace_objects.filter(id=key),
            "locked_version__environment_id",
        ).first()
        if key
        else None
    )
    if evaluation is None:
        raise _refuse("evaluation_not_found", "unknown evaluation", 404)
    return cast(RlEvaluation, evaluation)


def _live_counts(evaluation: RlEvaluation) -> Counts:
    if evaluation.mode == HOSTED_AGENT:
        return _hosted_counts(evaluation)
    from simulate.services.rl_test_trials import counts

    return cast(Counts, counts(evaluation))


def _finalize_counts(evaluation: RlEvaluation, live: Counts) -> Counts:
    if evaluation.state in _TERMINAL_STATES:
        return Counts(
            graded=evaluation.graded,
            passed=evaluation.passed,
            failed=evaluation.failed,
            reward_sum=live.reward_sum,
            reward_count=live.reward_count,
            ungraded_by=Counter(evaluation.ungraded_by or {}),
            per_task=live.per_task,
            harness_episodes=live.harness_episodes,
        )
    return live


def _counts_of(evaluation: RlEvaluation) -> Counts:
    return _finalize_counts(evaluation, _live_counts(evaluation))


def _counts_by_evaluation(
    evaluations: Sequence[RlEvaluation],
) -> dict[uuid.UUID, Counts]:
    result: dict[uuid.UUID, Counts] = {}
    policy_evals = [ev for ev in evaluations if ev.mode != HOSTED_AGENT]
    hosted_evals = [ev for ev in evaluations if ev.mode == HOSTED_AGENT]

    if policy_evals:
        live_by_id: dict[uuid.UUID, Counts] = {ev.id: Counts() for ev in policy_evals}
        for (
            eval_id,
            task,
            state,
            reward,
            code,
        ) in RlEvaluationTrial.no_workspace_objects.filter(
            evaluation_id__in=list(live_by_id.keys()),
            state__in=(
                RlEvaluationTrial.State.GRADED,
                RlEvaluationTrial.State.UNGRADED,
            ),
        ).values_list("evaluation_id", "task", "state", "reward", "ungraded_code"):
            live_by_id[eval_id].add(
                reward if state == RlEvaluationTrial.State.GRADED else None,
                code,
                task_key=task,
            )
        for ev in policy_evals:
            result[ev.id] = _finalize_counts(ev, live_by_id[ev.id])

    if hosted_evals:
        with_runs = [ev for ev in hosted_evals if ev.run_id is not None]
        if with_runs:
            prefetch_related_objects(
                with_runs,
                Prefetch(
                    "run__scenario_executions",
                    queryset=HostedHarnessExecution.objects.select_related(
                        "source_scenario", "receipt", "call_execution"
                    ),
                ),
            )
        test_keys_cache: dict[uuid.UUID, set[str]] = {}
        for ev in hosted_evals:
            result[ev.id] = _finalize_counts(
                ev, _hosted_counts(ev, test_keys_cache=test_keys_cache)
            )
    return result


def exposures_of(evaluation: RlEvaluation) -> int:
    return int(
        _exposed(
            RlEvaluation.no_workspace_objects.filter(
                organization_id=evaluation.organization_id,
                target_key=evaluation.target_key,
                created_at__lte=evaluation.created_at,
            )
        ).count()
    )


def _exposures_by_evaluation(
    evaluations: Sequence[RlEvaluation],
) -> dict[uuid.UUID, int]:
    pairs = {(ev.organization_id, ev.target_key) for ev in evaluations}
    if not pairs:
        return {}
    org_ids = {org_id for org_id, _ in pairs}
    target_keys = {target_key for _, target_key in pairs}
    timestamps_by_pair: dict[tuple[Any, str], list[datetime]] = defaultdict(list)
    for org_id, target_key, created_at in (
        _exposed(
            RlEvaluation.no_workspace_objects.filter(
                organization_id__in=org_ids,
                target_key__in=target_keys,
            )
        )
        .order_by("created_at")
        .values_list("organization_id", "target_key", "created_at")
    ):
        pair = (org_id, target_key)
        if pair in pairs and created_at is not None:
            timestamps_by_pair[pair].append(created_at)
    return {
        ev.id: (
            bisect_right(
                timestamps_by_pair[(ev.organization_id, ev.target_key)],
                ev.created_at,
            )
            if ev.created_at is not None
            else 0
        )
        for ev in evaluations
    }


def _in_flight_of(evaluation: RlEvaluation) -> tuple[int, int]:
    """(running, waiting) trials of a running policy_only evaluation; (0, 0) otherwise."""
    if (
        evaluation.mode != RlEvaluation.Mode.POLICY_ONLY
        or evaluation.state != RlEvaluation.State.RUNNING
    ):
        return 0, 0
    by_state = dict(
        evaluation.trial_rows.filter(state__in=("running", "pending"))
        .values_list("state")
        .annotate(n=Count("id"))
    )
    return by_state.get("running", 0), by_state.get("pending", 0)


def _in_flight_by_evaluation(
    evaluations: Sequence[RlEvaluation],
) -> dict[uuid.UUID, tuple[int, int]]:
    running_ids = [
        ev.id
        for ev in evaluations
        if ev.mode == RlEvaluation.Mode.POLICY_ONLY
        and ev.state == RlEvaluation.State.RUNNING
    ]
    if not running_ids:
        return {}
    counts_map: dict[uuid.UUID, dict[str, int]] = defaultdict(dict)
    for eval_id, state, count in (
        RlEvaluationTrial.no_workspace_objects.filter(
            evaluation_id__in=running_ids,
            state__in=("running", "pending"),
        )
        .values_list("evaluation_id", "state")
        .annotate(n=Count("id"))
    ):
        counts_map[eval_id][state] = count
    return {
        eval_id: (
            counts_map[eval_id].get("running", 0),
            counts_map[eval_id].get("pending", 0),
        )
        for eval_id in running_ids
    }


def _mean_reward(
    evaluation: RlEvaluation, counts: Counts, *, rated: bool
) -> float | None:
    if not rated or counts.graded <= 0 or counts.reward_count <= 0:
        return None
    return round(counts.reward_sum / counts.reward_count, 4)


def held_out_pass_rate(evaluation: RlEvaluation) -> float | None:
    if evaluation.state != RlEvaluation.State.COMPLETED:
        return None
    if evaluation.harnesses:
        return cast(float | None, evaluation_view(evaluation)["pass_rate"])
    min_coverage = int(settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT)
    covered = evaluation.graded * 100 >= evaluation.total * min_coverage
    if not covered or evaluation.graded <= 0:
        return None
    return round(evaluation.passed / evaluation.graded, 4)


def _render_evaluation_view(
    evaluation: RlEvaluation,
    *,
    counts: Counts,
    running: int,
    waiting: int,
    test_exposures: int,
) -> dict[str, Any]:
    from simulate.services.run_compare import wilson_interval

    total = evaluation.total
    min_coverage = int(settings.RL_TEST_EVALUATION_MIN_COVERAGE_PERCENT)
    coverage_too_low = counts.graded * 100 < total * min_coverage
    harnesses = list(getattr(evaluation, "harnesses", None) or [])
    terminal = evaluation.state in _TERMINAL_STATES
    per_harness_out: dict[str, dict[str, Any]] | None = None
    if harnesses:
        per_harness_map, all_covered = rl_harness.compute_per_harness(
            counts.harness_episodes,
            harnesses,
            min_coverage_percent=min_coverage,
        )
        if not all_covered:
            coverage_too_low = True
        if terminal:
            per_harness_out = per_harness_map
    rated = (
        evaluation.state == RlEvaluation.State.COMPLETED
        and counts.graded > 0
        and not coverage_too_low
    )
    pass_rate = round(counts.passed / counts.graded, 4) if rated else None
    interval = (
        [round(end, 4) for end in wilson_interval(counts.passed, counts.graded)]
        if rated
        else None
    )
    mean_reward = _mean_reward(evaluation, counts, rated=rated)
    ungraded = (
        sum(counts.ungraded_by.values())
        if evaluation.mode == HOSTED_AGENT and not terminal
        else max(0, total - counts.graded - running - waiting)
    )
    return {
        "evaluation_id": str(evaluation.id),
        "env_name": evaluation.env_name,
        "checkpoint_id": evaluation.checkpoint_id,
        "mode": evaluation.mode,
        "split": TaskSplit.TEST,
        "state": evaluation.state,
        "stop_reason": evaluation.stop_reason or None,
        "trials_per_task": evaluation.trials,
        "test_tasks": evaluation.test_tasks,
        "total": total,
        "graded": counts.graded,
        "passed": counts.passed if terminal else None,
        "failed": counts.failed if terminal else None,
        # Finished without a grade. Trials still playing or not started are not in it.
        "ungraded": ungraded,
        # Trials playing now. Always 0 once the evaluation ends, and for hosted_agent.
        "running": running,
        # Trials not started yet: waiting for a test place in the org, for admissions, or for
        # this evaluation's parallelism. Always 0 for hosted_agent.
        "waiting": waiting,
        "ungraded_by": dict(sorted(counts.ungraded_by.items())),
        "per_task": (
            [
                task_counts.as_dict(_opaque_task_id(evaluation, task_key))
                for task_key, task_counts in sorted(
                    counts.per_task.items(),
                    key=lambda item: _opaque_task_id(evaluation, item[0]),
                )
            ]
            if terminal
            else []
        ),
        "pass_rate": pass_rate,
        "pass_rate_wilson_95": interval,
        "mean_reward": mean_reward,
        "harnesses": harnesses,
        "per_harness": per_harness_out,
        "coverage_too_low": coverage_too_low,
        "limited_validation": evaluation.test_tasks < HELD_BACK_VERIFIED_MIN,
        "test_exposures": test_exposures,
        "reward_definition": (
            REWARD_DEFINITION
            if evaluation.mode == HOSTED_AGENT
            else rl_sessions.REWARD_VERSION
        ),
        "provenance": evaluation.release,
        "created_at": evaluation.created_at.isoformat()
        if evaluation.created_at
        else None,
        "ended_at": evaluation.ended_at.isoformat() if evaluation.ended_at else None,
    }


def evaluation_view(evaluation: RlEvaluation) -> dict[str, Any]:
    """What a trainer reads: counts, a rate, a range, and (once terminal) opaque per-task pass
    counts. Never task names, transcripts, or judge reasons."""
    counts = _counts_of(evaluation)
    running, waiting = _in_flight_of(evaluation)
    return _render_evaluation_view(
        evaluation,
        counts=counts,
        running=running,
        waiting=waiting,
        test_exposures=exposures_of(evaluation),
    )


def evaluation_views(
    evaluations: Sequence[RlEvaluation],
) -> dict[uuid.UUID, dict[str, Any]]:
    """Batch version of ``evaluation_view`` with constant queries per evaluation kind."""
    unique = list({ev.id: ev for ev in evaluations}.values())
    if not unique:
        return {}
    counts_map = _counts_by_evaluation(unique)
    in_flight_map = _in_flight_by_evaluation(unique)
    exposures_map = _exposures_by_evaluation(unique)
    return {
        ev.id: _render_evaluation_view(
            ev,
            counts=counts_map[ev.id],
            running=in_flight_map.get(ev.id, (0, 0))[0],
            waiting=in_flight_map.get(ev.id, (0, 0))[1],
            test_exposures=exposures_map[ev.id],
        )
        for ev in unique
    }


__all__ = [
    "advance_all",
    "advance_one",
    "evaluation_of",
    "evaluation_view",
    "evaluation_views",
    "start_evaluation",
    "start_hosted_auto_evaluation",
]

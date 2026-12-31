"""Attempt label parsing, ``RlTrainingRun`` grouping, and the finish endpoint."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from simulate.models import RlEvaluation, RlTrainingRun
from simulate.services.hosted_harness import HostedHarnessError


def _label_invalid(message: str) -> HostedHarnessError:
    return HostedHarnessError("label_invalid", message, status_code=400)


def parse_attempt_labels(
    *,
    training_run: Any = None,
    round_value: Any = None,
    checkpoint: Any = None,
    training_run_present: bool = False,
    round_present: bool = False,
    checkpoint_present: bool = False,
) -> tuple[str | None, int | None, str]:
    """Validate optional attempt labels from headers or JSON body."""
    parsed_run: str | None = None
    if training_run_present or training_run is not None:
        if not isinstance(training_run, str):
            raise _label_invalid("training_run must be a 1 to 128 character string.")
        stripped = training_run.strip()
        if not stripped or len(stripped) > 128:
            raise _label_invalid("training_run must be 1 to 128 characters.")
        parsed_run = stripped

    parsed_round: int | None = None
    if round_present or round_value is not None:
        if isinstance(round_value, bool):
            raise _label_invalid("round must be an integer >= 0.")
        if isinstance(round_value, int):
            parsed_round = round_value
        elif isinstance(round_value, str):
            raw = round_value.strip()
            if not raw or not raw.isdigit():
                raise _label_invalid("round must be an integer >= 0.")
            parsed_round = int(raw)
        else:
            raise _label_invalid("round must be an integer >= 0.")
        if parsed_round < 0:
            raise _label_invalid("round must be an integer >= 0.")

    parsed_checkpoint = ""
    if checkpoint_present or checkpoint is not None:
        if not isinstance(checkpoint, str):
            raise _label_invalid("checkpoint must be a 1 to 128 character string.")
        stripped = checkpoint.strip()
        if not stripped or len(stripped) > 128:
            raise _label_invalid("checkpoint must be 1 to 128 characters.")
        parsed_checkpoint = stripped

    return parsed_run, parsed_round, parsed_checkpoint


def resolve_key_workspace(api_key, *, organization=None):
    """Return the API key's workspace, or the organization's default workspace."""
    workspace = getattr(api_key, "workspace", None)
    if workspace is not None:
        return workspace
    org = organization or getattr(api_key, "organization", None)
    if org is None:
        return None
    from accounts.models.workspace import Workspace
    from accounts.services.default_workspace import get_or_create_default_workspace

    default = Workspace.objects.filter(
        organization=org, is_default=True, is_active=True
    ).first()
    if default is not None:
        return default
    created_by = getattr(api_key, "user", None) or getattr(api_key, "created_by", None)
    if created_by is not None:
        default, _ = get_or_create_default_workspace(org, created_by=created_by)
        return default
    return None


def run_target_key(*, environment_id=None, suite_release_id=None) -> str:
    """The key a training run is saved under: its environment, else its ready release."""
    if environment_id is not None:
        return f"env:{environment_id}"
    if suite_release_id is not None:
        return f"release:{suite_release_id}"
    raise ValueError("environment or suite_release is required")


def join_or_create_training_run(
    *,
    organization,
    workspace,
    environment=None,
    suite_release=None,
    name: str,
    trains: str,
    api_key=None,
    round_value: int | None = None,
    checkpoint: str = "",
) -> RlTrainingRun:
    """Join an existing ``RlTrainingRun`` or create one; refuse cross-kind mixing."""
    from simulate.services.harness_agent_versions import advisory_xact_lock

    resolved_workspace = (
        workspace
        if workspace is not None
        else resolve_key_workspace(api_key, organization=organization)
    )
    target_key = run_target_key(
        environment_id=getattr(environment, "id", None),
        suite_release_id=getattr(suite_release, "id", None),
    )

    with transaction.atomic():
        ws_key = str(getattr(resolved_workspace, "id", "") or "")
        advisory_xact_lock(
            f"rl-training-run:{organization.id}:{ws_key}:{target_key}:{name}"
        )
        run = (
            RlTrainingRun.no_workspace_objects.select_for_update()
            .filter(
                organization=organization,
                workspace=resolved_workspace,
                target_key=target_key,
                name=name,
                deleted=False,
            )
            .first()
        )
        if run is not None:
            if run.trains != trains:
                kind_label = (
                    "a model"
                    if run.trains == RlTrainingRun.Trains.MODEL
                    else "an agent"
                )
                raise HostedHarnessError(
                    "training_run_kind_mismatch",
                    f"This training run trains {kind_label}; use another name.",
                    status_code=409,
                )
            if run.state == RlTrainingRun.State.CANCELLED:
                raise HostedHarnessError(
                    "training_run_cancelled",
                    "This training run was cancelled; use another name.",
                    status_code=409,
                )
            update_fields: list[str] = []
            if run.state in (RlTrainingRun.State.FINISHED, RlTrainingRun.State.FAILED):
                run.state = RlTrainingRun.State.RUNNING
                run.finished_at = None
                update_fields.extend(["state", "finished_at"])
            if round_value is not None and (
                run.last_round is None or round_value >= run.last_round
            ):
                run.last_round = round_value
                update_fields.append("last_round")
            if checkpoint and checkpoint != run.last_checkpoint:
                run.last_checkpoint = checkpoint
                update_fields.append("last_checkpoint")
            if run.api_key_id is None and api_key is not None:
                run.api_key = api_key
                update_fields.append("api_key")
            if run.workspace_id is None and resolved_workspace is not None:
                run.workspace = resolved_workspace
                update_fields.append("workspace")
            run.save(update_fields=[*update_fields, "updated_at"])
            return run

        return RlTrainingRun.no_workspace_objects.create(
            organization=organization,
            workspace=resolved_workspace,
            environment=environment,
            suite_release=suite_release,
            target_key=target_key,
            name=name,
            trains=trains,
            api_key=api_key,
            state=RlTrainingRun.State.RUNNING,
            last_round=round_value,
            last_checkpoint=checkpoint,
        )


def training_run_of(
    request, name: str, *, env_name=None, workspace=None, target_key: str | None = None
) -> RlTrainingRun:
    """The caller's training run of this name, on ``target_key`` or on the environment either
    start names ``env_name`` when given; 404 if none."""
    from simulate.services import rl_runs, rl_sessions

    qs = rl_sessions.rl_scope(
        request,
        RlTrainingRun.no_workspace_objects.select_related(
            "environment", "suite_release__environment"
        ).filter(name=name, deleted=False),
        "environment_id",
    )
    target_keys = [target_key] if target_key is not None else []
    if not target_keys and env_name:
        refused = None
        try:
            playable = rl_sessions.resolve_playable(request, env_name)
            target_keys.append(
                run_target_key(
                    environment_id=getattr(playable.lock, "environment_id", None),
                    suite_release_id=getattr(playable.suite_release, "id", None),
                )
            )
        except HostedHarnessError as exc:
            refused = exc
        try:
            # POST /runs starts on the caller's lock by its own name, sealed or not.
            lock = rl_runs._authored_lock(request, env_name)
            target_keys.append(run_target_key(environment_id=lock.environment_id))
        except HostedHarnessError:
            if refused is not None:
                raise refused from None
    if not target_keys and workspace is not None:
        qs = qs.filter(Q(workspace=workspace) | Q(workspace__isnull=True))
    qs = qs.order_by("-created_at")
    # A session's environment first: the run finish found there before is still found.
    run: RlTrainingRun | None = None
    for scoped in [qs.filter(target_key=key) for key in target_keys] or [qs]:
        run = scoped.first()
        if run is not None:
            break
    if run is None:
        raise HostedHarnessError(
            "training_run_not_found",
            f"No training run named '{name}'.",
            status_code=404,
        )
    return run


def finish_training_run(request, body: Mapping[str, Any]) -> dict[str, Any]:
    """Mark a labelled training run finished and optionally start its held-out evaluation."""
    from simulate.services import rl_evaluations, rl_sessions
    from simulate.services.harness_environment import environment_name

    name = str(body.get("training_run") or "").strip()
    if not name or len(name) > 128:
        raise _label_invalid("training_run must be 1 to 128 characters.")

    checkpoint_raw = body.get("checkpoint")
    checkpoint = ""
    if checkpoint_raw is not None:
        checkpoint = str(checkpoint_raw).strip()
        if len(checkpoint) > 128:
            raise _label_invalid("checkpoint must be 1 to 128 characters.")

    organization = rl_sessions.request_organization(request)
    key = getattr(request, "org_api_key", None)
    key_workspace = resolve_key_workspace(key, organization=organization)
    env_name = body.get("env_name") or request.headers.get("X-Deployment")

    run = training_run_of(request, name, env_name=env_name, workspace=key_workspace)

    policy = body.get("policy")
    checkpoint_id = checkpoint or run.last_checkpoint
    resolved_env_name = ""
    if policy is not None:
        if not checkpoint_id:
            raise _label_invalid("checkpoint is required when policy is provided.")
        if run.environment is not None:
            active_lock = (
                rl_sessions.active_locks(request)
                .filter(environment=run.environment)
                .select_related("environment", "environment_version", "suite_version")
                .first()
            )
            if active_lock is not None:
                resolved_env_name = rl_sessions.Playable.of(
                    active_lock
                ).public_name or environment_name(run.environment)
            else:
                resolved_env_name = environment_name(run.environment)
        elif run.suite_release is not None:
            resolved_env_name = (
                f"{run.suite_release.environment.name}"
                f"{rl_sessions.READY_NAME_SEPARATOR}"
                f"{run.suite_release.name}"
            )
        else:
            raise HostedHarnessError(
                "training_run_not_found",
                f"Training run '{name}' has no environment.",
                status_code=404,
            )

    target_state = (
        RlTrainingRun.State.CANCELLED
        if str(body.get("state") or "").strip().lower() == "cancelled"
        else RlTrainingRun.State.FINISHED
    )

    with transaction.atomic():
        run = (
            RlTrainingRun.no_workspace_objects.select_for_update()
            .filter(pk=run.pk)
            .first()
            or run
        )
        update_fields: list[str] = []
        if checkpoint and checkpoint != run.last_checkpoint:
            run.last_checkpoint = checkpoint
            update_fields.append("last_checkpoint")
        if run.state != RlTrainingRun.State.FAILED and run.state != target_state:
            run.state = target_state
            if run.finished_at is None:
                run.finished_at = timezone.now()
                update_fields.append("finished_at")
            update_fields.append("state")
        if update_fields:
            run.save(update_fields=[*update_fields, "updated_at"])

        if policy is None:
            existing_eval = (
                RlEvaluation.no_workspace_objects.filter(training_run=run)
                .order_by("-created_at")
                .first()
            )
            return {
                "training_run": run.name,
                "state": run.state,
                "evaluation_id": str(existing_eval.id)
                if existing_eval is not None
                else None,
            }

        evaluation, _ = rl_evaluations.start_evaluation(
            {
                "env_name": resolved_env_name,
                "training_run": run.name,
                "checkpoint_id": checkpoint_id,
                "mode": rl_evaluations.POLICY_ONLY,
                "policy": policy,
                "trials": body.get("trials", 1),
            },
            organization=organization,
            workspace=key_workspace,
            api_key=key,
            training_run=run,
            auto_started=True,
            idempotency_key=request.headers.get("Idempotency-Key", "").strip() or None,
            env_name=resolved_env_name,
            request=request,
        )
        return {
            "training_run": run.name,
            "state": run.state,
            "evaluation_id": str(evaluation.id),
        }


TRAINING_RUN_IDLE_SECONDS = 24 * 60 * 60
TRAINING_RUN_FAILED_GRACE_SECONDS = 5 * 60


def _linked_hosted_jobs_qs():
    from django.db.models import OuterRef, TextField
    from django.db.models.fields.json import KT
    from django.db.models.functions import Cast

    from simulate.models import HostedHarnessJob

    return HostedHarnessJob.no_workspace_objects.annotate(
        _training_run_id=KT("payload__metadata__training_run_id")
    ).filter(
        organization_id=OuterRef("organization_id"),
        deleted=False,
        _training_run_id=Cast(OuterRef("pk"), TextField()),
    )


def sweep_failed_training_runs(
    *, grace_seconds: int = TRAINING_RUN_FAILED_GRACE_SECONDS
) -> int:
    """Close RUNNING training runs whose linked hosted jobs all failed and settled past
    ``grace_seconds`` (with no sessions), marking them FAILED in a single atomic UPDATE."""
    from datetime import timedelta

    from django.db.models import Exists, OuterRef

    from simulate.models import HostedHarnessJob, RlSession

    now = timezone.now()
    cutoff = now - timedelta(seconds=grace_seconds)

    any_session = Exists(
        RlSession.no_workspace_objects.filter(
            training_run_id=OuterRef("pk"),
            deleted=False,
        )
    )
    linked_jobs = _linked_hosted_jobs_qs()
    failed_job = Exists(linked_jobs.filter(state=HostedHarnessJob.State.FAILED))
    non_failed_job = Exists(linked_jobs.exclude(state=HostedHarnessJob.State.FAILED))
    recent_job = Exists(linked_jobs.filter(updated_at__gt=cutoff))
    return (
        RlTrainingRun.no_workspace_objects.filter(
            state=RlTrainingRun.State.RUNNING,
            deleted=False,
            updated_at__lte=cutoff,
        )
        .filter(failed_job, ~non_failed_job, ~recent_job, ~any_session)
        .update(
            state=RlTrainingRun.State.FAILED,
            finished_at=now,
            updated_at=now,
        )
    )


def sweep_idle_training_runs() -> int:
    """Close RUNNING training runs idle past TRAINING_RUN_IDLE_SECONDS with no recent or
    live RlSession and no active HostedHarnessJob (excluding runs whose linked jobs all
    failed), in a single atomic UPDATE."""
    from datetime import timedelta

    from django.db.models import Exists, OuterRef

    from simulate.models import HostedHarnessJob, RlSession
    from simulate.services.hosted_harness import TERMINAL_JOB_STATES
    from simulate.services.rl_sessions import LIVE_STATES

    now = timezone.now()
    cutoff = now - timedelta(seconds=TRAINING_RUN_IDLE_SECONDS)

    any_session = Exists(
        RlSession.no_workspace_objects.filter(
            training_run_id=OuterRef("pk"),
            deleted=False,
        )
    )
    recent_session = Exists(
        RlSession.no_workspace_objects.filter(
            training_run_id=OuterRef("pk"),
            deleted=False,
            last_seen_at__gt=cutoff,
        )
    )
    live_session = Exists(
        RlSession.no_workspace_objects.filter(
            training_run_id=OuterRef("pk"),
            deleted=False,
            state__in=LIVE_STATES,
        )
    )
    linked_jobs = _linked_hosted_jobs_qs()
    active_job = Exists(
        linked_jobs.filter(
            Q(updated_at__gt=cutoff) | ~Q(state__in=TERMINAL_JOB_STATES),
        )
    )
    all_failed_jobs = (
        Q(Exists(linked_jobs.filter(state=HostedHarnessJob.State.FAILED)))
        & ~Q(Exists(linked_jobs.exclude(state=HostedHarnessJob.State.FAILED)))
        & ~Q(any_session)
    )
    return (
        RlTrainingRun.no_workspace_objects.filter(
            state=RlTrainingRun.State.RUNNING,
            deleted=False,
            updated_at__lte=cutoff,
        )
        .filter(~recent_session, ~live_session, ~active_job)
        .exclude(all_failed_jobs)
        .update(
            state=RlTrainingRun.State.FINISHED,
            finished_at=now,
            updated_at=now,
        )
    )


__all__ = [
    "TRAINING_RUN_FAILED_GRACE_SECONDS",
    "TRAINING_RUN_IDLE_SECONDS",
    "finish_training_run",
    "join_or_create_training_run",
    "parse_attempt_labels",
    "sweep_failed_training_runs",
    "sweep_idle_training_runs",
    "training_run_of",
]

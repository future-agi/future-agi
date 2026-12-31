"""RL UI read & action services for runs, run page, held-out evaluations, and compare."""

from __future__ import annotations

import uuid
from collections import Counter, defaultdict
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from decimal import Decimal
from typing import Any

from django.conf import settings
from django.db import transaction
from django.db.models import (
    CharField,
    Exists,
    OuterRef,
    Prefetch,
    Q,
    prefetch_related_objects,
)
from django.db.models.fields.json import KeyTextTransform, KeyTransform
from django.db.models.functions import Cast
from django.utils import timezone

from accounts.models.user import OrgApiKey
from simulate.models import (
    HarnessLockedVersion,
    HostedHarnessJob,
    RlEvaluation,
    RlSession,
    RlTrainingRun,
)
from simulate.models.hosted_harness import (
    HostedHarnessExecution,
    TaskSplit,
)
from simulate.selectors import rl_ready
from simulate.selectors.agent_environments import LISTED
from simulate.services import (
    rl_corpora,
    rl_credits,
    rl_evaluations,
    rl_runs,
    rl_sessions,
)
from simulate.services.harness_environment import environment_name
from simulate.services.harness_versioning.locked_versions import (
    lock_drift,
    ready_names,
)
from simulate.services.harness_versioning.versions import default_pair
from simulate.services.hosted_harness import HostedHarnessError
from tfc.middleware.workspace_context import get_current_workspace


def _refuse(
    code: str,
    message: str,
    status_code: int = 400,
    *,
    details: dict[str, Any] | None = None,
) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code, details=details)


def _not_locked() -> HostedHarnessError:
    return _refuse("not_locked", "This environment has no active lock.", 409)


_PASS_REWARD_THRESHOLD = 1.0


def pass_rate(passed: int, scored: int) -> float | None:
    return round(passed / scored, 4) if scored > 0 else None


def not_scored(attempts: int, scored: int, running: int) -> int:
    """Attempts that ended without a score; one still being played is not counted yet."""
    return attempts - scored - running


def session_result(session: RlSession) -> tuple[str, bool, bool, str | None]:
    """Return ``(result, scored, passed, not_scored_reason)`` for an ``RlSession``."""
    outcome = session.outcome
    if outcome in ("complete", "step_limit"):
        if session.reward is None:
            return "not_scored", False, False, "grading_error"
        passed = float(session.reward) >= _PASS_REWARD_THRESHOLD
        return ("passed" if passed else "failed"), True, passed, None
    if outcome == "running":
        return "running", False, False, None
    if outcome == "cancelled":
        return "cancelled", False, False, session.cancel_reason or "cancelled"
    return "not_scored", False, False, "grading_error"


def hosted_result(
    run: HostedHarnessJob, execution: HostedHarnessExecution
) -> tuple[str, float | None, bool, bool, str | None]:
    """Return ``(result, reward, scored, passed, not_scored_reason)`` for a hosted episode."""
    status, value, reason = rl_runs._attempt_status(run, execution)
    if status == "complete" and value is not None:
        passed = float(value) >= _PASS_REWARD_THRESHOLD
        return ("passed" if passed else "failed"), float(value), True, passed, None
    if status == "running":
        return "running", None, False, False, None
    if status == "cancelled":
        return "cancelled", None, False, False, reason or "cancelled"
    return (
        "not_scored",
        None,
        False,
        False,
        reason or rl_runs.receipt_failure_reason(execution) or "grading_error",
    )


@dataclass(frozen=True)
class UiTarget:
    organization: Any
    workspace: Any
    environment: HostedHarnessJob | None
    lock: HarnessLockedVersion | None
    suite_release: Any
    env_name: str
    target_key: str
    run_target_key: str
    roster: Mapping[str, str] | rl_sessions._CorpusRosterProtocol
    playable: Any = None
    ready_sessions: Any = None
    # {lock id: its roster} of locks other than the active one, read once per request.
    past_rosters: dict[uuid.UUID, Mapping[str, str]] = field(
        default_factory=dict, compare=False
    )


def _environment_target(
    environment: HostedHarnessJob,
    lock: HarnessLockedVersion | None,
    *,
    playable: Any = None,
) -> UiTarget:
    """An authored environment's target. Its keys are the same whoever builds it; ``playable``
    (the lock's roster and public name) is only needed by pages that show scenarios."""
    return UiTarget(
        organization=environment.organization,
        workspace=environment.workspace,
        environment=environment,
        lock=lock,
        suite_release=None,
        env_name=(playable.public_name if playable is not None else None)
        or environment_name(environment),
        target_key=f"lock:{lock.id}" if lock is not None else f"env:{environment.id}",
        run_target_key=f"env:{environment.id}",
        roster=playable.roster if playable is not None else {},
        playable=playable,
    )


def resolve_ui_target(
    request,
    *,
    environment_id: uuid.UUID | None = None,
    suite_release_id: uuid.UUID | None = None,
    require_lock: bool = True,
) -> UiTarget:
    """Resolve and scope an authored environment or ready catalogue release."""
    if environment_id is not None:
        environment = (
            rl_sessions.rl_environments(request).filter(id=environment_id).first()
        )
        if environment is None:
            raise _refuse("environment_not_found", "No such environment.", 404)
        lock = (
            rl_sessions.active_locks(request)
            .filter(environment=environment)
            .select_related("environment", "environment_version", "suite_version")
            .first()
        )
        if lock is None:
            if require_lock:
                raise _not_locked()
            return _environment_target(environment, None)
        return _environment_target(
            environment, lock, playable=rl_sessions.Playable.of(lock)
        )

    if suite_release_id is not None:
        found = rl_ready.ready_access_release(request, suite_release_id)
        if found is None:
            raise _refuse("environment_not_found", "No such environment.", 404)
        suite, ready_sessions = found
        playable = rl_sessions.Playable.of_release(suite)
        org = rl_sessions.request_organization(request)
        ws = _request_workspace(request)
        return UiTarget(
            organization=org,
            workspace=ws,
            environment=None,
            lock=None,
            suite_release=suite,
            env_name=playable.public_name,
            target_key=f"release:{suite.id}",
            run_target_key=f"release:{suite.id}",
            roster=playable.roster,
            playable=playable,
            ready_sessions=ready_sessions,
        )

    raise _refuse("environment_not_found", "No such environment.", 404)


_DEFAULT_PAGE_SIZE = 50
_MAX_PAGE_SIZE = 200


def parse_pagination(request) -> tuple[int, int]:
    """Parse ``page`` (>= 1) and ``page_size`` (1..200) query params."""
    params = getattr(request, "validated_query_data", None)
    if not isinstance(params, dict):
        params = getattr(request, "query_params", {}) or {}
    try:
        page = max(1, int(params.get("page") or 1))
    except (TypeError, ValueError):
        page = 1
    try:
        raw_size = int(params.get("page_size") or _DEFAULT_PAGE_SIZE)
    except (TypeError, ValueError):
        raw_size = _DEFAULT_PAGE_SIZE
    page_size = max(1, min(_MAX_PAGE_SIZE, raw_size))
    return page, page_size


def paginate_items(items: list[Any], page: int, page_size: int) -> dict[str, Any]:
    page = max(1, page)
    page_size = max(1, min(_MAX_PAGE_SIZE, page_size))
    total = len(items)
    start = (page - 1) * page_size
    return {
        "count": total,
        "page": page,
        "page_size": page_size,
        "results": items[start : start + page_size],
    }


def paginate_queryset(qs, page: int, page_size: int) -> tuple[int, int, int, list[Any]]:
    page = max(1, page)
    page_size = max(1, min(_MAX_PAGE_SIZE, page_size))
    total = qs.count()
    start = (page - 1) * page_size
    return total, page, page_size, list(qs[start : start + page_size])


# A deleted training run is hidden: its attempts and held-out results show nowhere.
OF_SHOWN_RUN = Q(training_run__isnull=True) | Q(training_run__deleted=False)


def target_sessions_qs(
    target: UiTarget,
    *,
    defer_fields: tuple[str, ...] = ("moves", "first_message"),
):
    """Every RlSession read filters test_evaluation__isnull=True, split='train', and task!=''."""
    base = RlSession.no_workspace_objects.filter(
        OF_SHOWN_RUN,
        organization=target.organization,
        test_evaluation__isnull=True,
        split=TaskSplit.TRAIN,
    ).exclude(task="")
    if defer_fields:
        base = base.defer(*defer_fields)
    if target.environment is not None:
        return base.filter(locked_version__environment=target.environment)
    if target.workspace is None:
        return base.none()
    release_qs = (
        target.ready_sessions.filter(
            OF_SHOWN_RUN, test_evaluation__isnull=True, split=TaskSplit.TRAIN
        ).exclude(task="")
        if target.ready_sessions is not None
        else base.filter(
            suite_release=target.suite_release, locked_version__isnull=True
        )
    )
    if defer_fields:
        release_qs = release_qs.defer(*defer_fields)
    return release_qs.filter(workspace=target.workspace)


def target_hosted_jobs_qs(target: UiTarget):
    """Train-split hosted runs for this target, excluding blind test evaluations."""
    if target.environment is None:
        return HostedHarnessJob.no_workspace_objects.none()
    return _train_hosted_jobs().filter(
        organization=target.organization,
        locked_version__environment=target.environment,
    )


_EPISODES = Prefetch(
    "scenario_executions",
    queryset=HostedHarnessExecution.objects.select_related(
        "source_scenario", "receipt", "call_execution"
    ),
)


def _train_hosted_jobs():
    """Every train-split hosted run, less blind test evaluations and the hosted runs of a
    deleted training run (named in the payload, so matched as text), with what a row reads."""
    deleted_run = (
        RlTrainingRun.all_objects.filter(
            deleted=True, organization=OuterRef("organization")
        )
        .annotate(ref=Cast("id", CharField()))
        .filter(ref=OuterRef("training_run_ref"))
    )
    return (
        rl_runs._path_b_runs()
        .exclude(payload__metadata__has_key="rl_test_eval")
        .annotate(
            training_run_ref=KeyTextTransform(
                "training_run_id", KeyTransform("metadata", "payload")
            )
        )
        .exclude(Exists(deleted_run))
        .prefetch_related("attempts", _EPISODES)
    )


_target_sessions_qs = target_sessions_qs
_target_hosted_jobs_qs = target_hosted_jobs_qs


def _job_ui_state(state: str) -> str:
    if state == "completed":
        return "finished"
    if state in ("failed", "canceled", "cancelled"):
        return "cancelled"
    return "running"


def _eval_ui_state(state: str) -> str:
    if state == RlEvaluation.State.COMPLETED:
        return "finished"
    if state == RlEvaluation.State.FAILED:
        return "failed"
    if state == RlEvaluation.State.CANCELED:
        return "cancelled"
    return "running"


@dataclass
class _AttemptPoint:
    scenario: str
    round_num: int | None
    checkpoint: str
    scored: bool
    passed: bool
    finished: bool
    opened_at: datetime
    running: bool = False
    reward_version: str | None = None


def _session_point(session: RlSession) -> _AttemptPoint:
    result, scored, passed, _ = session_result(session)
    finished = session.finished_at is not None or session.state in (
        RlSession.State.CLOSED,
        RlSession.State.EXPIRED,
        RlSession.State.FAILED,
    )
    return _AttemptPoint(
        scenario=session.task or "",
        round_num=session.round,
        checkpoint=session.checkpoint or "",
        scored=scored,
        passed=passed,
        finished=finished,
        opened_at=session.created_at,
        running=result == "running",
        reward_version=rl_sessions.reward_version(session),
    )


def _job_points(job: HostedHarnessJob) -> list[_AttemptPoint]:
    metadata = (job.payload or {}).get("metadata") or {}
    round_num = metadata.get("round")
    checkpoint = str(metadata.get("checkpoint") or "")
    points: list[_AttemptPoint] = []
    for execution in job.scenario_executions.all():
        receipt = getattr(execution, "receipt", None)
        call_exec = getattr(execution, "call_execution", None)
        result, _, scored, passed, _ = hosted_result(job, execution)
        opened_at = (
            getattr(call_exec, "started_at", None)
            or getattr(call_exec, "created_at", None)
            or job.created_at
        )
        points.append(
            _AttemptPoint(
                scenario=execution.source_scenario.scenario_key,
                round_num=round_num if isinstance(round_num, int) else None,
                checkpoint=checkpoint,
                scored=scored,
                passed=passed,
                finished=receipt is not None,
                opened_at=opened_at,
                running=result == "running",
                reward_version=rl_runs.scored_reward_definition(execution),
            )
        )
    return points


def _named_versions(points: list[_AttemptPoint]) -> set[str]:
    """The reward definitions the scored attempts name."""
    return {p.reward_version for p in points if p.scored and p.reward_version}


def _held_out_versions(evals: list[RlEvaluation | None]) -> list[set[str]]:
    """The reward definitions each held-out evaluation's scored trials name (none for no
    evaluation), read together: two queries for the hosted ones, one for the rest."""
    points: dict[uuid.UUID, list[_AttemptPoint]] = {
        ev.id: [] for ev in evals if ev is not None
    }
    hosted = [ev for ev in evals if ev is not None and ev.run_id is not None]
    if hosted:
        prefetch_related_objects(
            hosted, Prefetch("run__scenario_executions", queryset=_EPISODES.queryset)
        )
        points.update({ev.id: _job_points(ev.run) for ev in hosted if ev.run})
    played = points.keys() - {ev.id for ev in hosted}
    if played:
        sessions = RlSession.no_workspace_objects.filter(test_evaluation__in=played)
        for s in sessions.defer("moves", "first_message"):
            if (evaluation_id := s.test_evaluation_id) is not None:
                points[evaluation_id].append(_session_point(s))
    return [_named_versions(points[ev.id]) if ev is not None else set() for ev in evals]


def _eval_lock_id(ev: RlEvaluation) -> str | None:
    """The lock a held-out result was measured on, so a run's results from several locks
    say which is which."""
    return str(ev.locked_version_id) if ev.locked_version_id else None


def _eval_summary(ev: RlEvaluation, view: dict[str, Any]) -> dict[str, Any]:
    return {
        "evaluation_id": str(ev.id),
        "lock": _eval_lock_id(ev),
        "state": _eval_ui_state(ev.state),
        "checkpoint": ev.checkpoint_id,
        "pass_rate": view["pass_rate"],
        "ci95": view["pass_rate_wilson_95"],
        "coverage_too_low": view["coverage_too_low"],
        "harnesses": view.get("harnesses") or [],
        "per_harness": view.get("per_harness"),
    }


def _eta_seconds(ev: RlEvaluation, view: dict[str, Any]) -> int | None:
    if ev.state != RlEvaluation.State.RUNNING or view["graded"] == 0:
        return None
    remaining = max(0, view["total"] - view["graded"] - view["ungraded"])
    if remaining == 0:
        return 0
    if ev.mode == RlEvaluation.Mode.POLICY_ONLY:
        finished = [
            (c, f)
            for c, f in RlSession.no_workspace_objects.filter(
                test_evaluation=ev, finished_at__isnull=False
            ).values_list("created_at", "finished_at")
            if c is not None and f is not None
        ]
        if not finished:
            return None
        avg_sec = sum((f - c).total_seconds() for c, f in finished) / len(finished)
        return max(0, int(round(remaining * avg_sec / max(view["running"], 1))))

    if ev.run is None:
        return None
    timings = [
        (s, e)
        for s, e in ev.run.scenario_executions.filter(
            call_execution__started_at__isnull=False,
            call_execution__ended_at__isnull=False,
        ).values_list("call_execution__started_at", "call_execution__ended_at")
        if s is not None and e is not None
    ]
    if not timings:
        return None
    avg_sec = sum((e - s).total_seconds() for s, e in timings) / len(timings)
    parallelism = int((ev.run.payload or {}).get("parallelism") or 1)
    return max(0, int(round(remaining * avg_sec / max(parallelism, 1))))


def held_out_view(
    ev: RlEvaluation,
    *,
    run_ref: str | None = None,
    view: dict[str, Any] | None = None,
) -> dict[str, Any]:
    view = view if view is not None else rl_evaluations.evaluation_view(ev)
    resolved_ref = run_ref
    if resolved_ref is None:
        if ev.training_run_id is not None:
            resolved_ref = f"tr_{ev.training_run_id}"
        elif ev.source_run_id is not None:
            resolved_ref = f"hr_{ev.source_run_id}"
    trains = "agent" if ev.mode == RlEvaluation.Mode.HOSTED_AGENT else "model"
    return {
        "evaluation_id": str(ev.id),
        "lock": _eval_lock_id(ev),
        "checkpoint": ev.checkpoint_id,
        "trains": trains,
        "run_ref": resolved_ref,
        "state": _eval_ui_state(ev.state),
        "auto_started": ev.auto_started,
        "total": view["total"],
        "graded": view["graded"],
        "running": view["running"],
        "waiting": view["waiting"],
        "ungraded": view["ungraded"],
        "eta_seconds": _eta_seconds(ev, view),
        "pass_rate": view["pass_rate"],
        "ci95": view["pass_rate_wilson_95"],
        "coverage_too_low": view["coverage_too_low"],
        "harnesses": view.get("harnesses") or [],
        "per_harness": view.get("per_harness"),
        "mean_reward": view.get("mean_reward"),
        "started_at": (ev.started_at or ev.created_at).isoformat(),
        "ended_at": ev.ended_at.isoformat() if ev.ended_at else None,
    }


def _by_round_points(points: list[_AttemptPoint]) -> list[dict[str, Any]]:
    has_rounds = any(p.round_num is not None for p in points)
    buckets: dict[Any, list[_AttemptPoint]] = defaultdict(list)
    for p in points:
        key = p.round_num if has_rounds else p.opened_at.date().isoformat()
        if has_rounds and key is None:
            continue
        buckets[key].append(p)
    rows: list[dict[str, Any]] = []
    for key in sorted(buckets):
        grp = buckets[key]
        attempts = len(grp)
        scored = sum(1 for p in grp if p.scored)
        passed = sum(1 for p in grp if p.passed)
        pass_rate = round(passed / scored, 4) if scored > 0 else None
        checkpoints = [p.checkpoint for p in grp if p.checkpoint]
        rows.append(
            {
                "round": key if has_rounds else None,
                "date": None if has_rounds else key,
                "attempts": attempts,
                "scored": scored,
                "passed": passed,
                "pass_rate": pass_rate,
                "checkpoint": checkpoints[-1] if checkpoints else None,
            }
        )
    return rows


def catalog_metadata_for_target(target: UiTarget) -> dict[str, Any]:
    """Read-only license and backed-count metadata for a resolved RL UI target.

    Reads ``RlCatalogEntry`` / pinned manifest without recomputing task counts or writing DB rows.
    Only enriches system/builtin or digest-matched releases; arbitrary org-owned environments
    never inherit ALK license badges or counts by name collision.
    """
    from simulate.services import rl_catalog_seed

    suite = target.suite_release
    suite_digest = getattr(suite, "digest", None) or None
    is_system = suite is not None and getattr(suite, "organization_id", None) is None
    candidate_name = (
        (getattr(suite, "name", None) or target.env_name or None) if is_system else None
    )
    meta = rl_catalog_seed.lookup_catalog_metadata(
        name=candidate_name,
        suite_digest=suite_digest,
        is_system=is_system,
    )
    if meta is not None:
        return meta
    return {
        "license_spdx": None,
        "license_label": None,
        "commercial_use": None,
        "backed_task_count": None,
        "upstream_total_tasks": None,
        "evaluation_only": None,
        "domain": None,
        "module": None,
        "attribution": None,
    }


def lock_ref(lock: HarnessLockedVersion | None) -> dict[str, Any] | None:
    """What a screen shows to name one lock: its id, label and the dates it was active."""
    if lock is None:
        return None
    return {
        "id": str(lock.id),
        "label": lock.label,
        "locked_at": lock.locked_at.isoformat(),
        "unlocked_at": lock.unlocked_at.isoformat() if lock.unlocked_at else None,
    }


def _build_run_entries(
    target: UiTarget,
    *,
    lock: HarnessLockedVersion | None = None,
    all_locks: bool = False,
) -> list[dict[str, Any]]:
    """The target's runs, newest first. ``lock`` keeps only the attempts played on that
    lock, the runs that have any, and that lock's held-out evaluations. ``all_locks`` (pages
    that show a run's history) keeps each run's held-out results from every lock the
    environment has had; otherwise only the target's own lock counts, as comparisons need."""
    return _entries_from(target, _fetch_run_inputs(target, lock, all_locks), lock)


@dataclass
class _RunInputs:
    """What a target's run rows are built from: its train attempts oldest first, its training
    runs and held-out evaluations newest first, and each attempt's credits."""

    sessions: list[RlSession]
    jobs: list[HostedHarnessJob]
    training_runs: list[RlTrainingRun]
    evals: list[RlEvaluation]
    session_credits: dict[uuid.UUID, Decimal | None]
    execution_credits: dict[uuid.UUID, Decimal | None]


def _fetch_run_inputs(
    target: UiTarget, lock: HarnessLockedVersion | None, all_locks: bool
) -> _RunInputs:
    """One target's ``_RunInputs``; see _build_run_entries for ``lock`` and ``all_locks``."""
    sessions_qs = _target_sessions_qs(target).select_related(
        "training_run", "locked_version"
    )
    jobs_qs = _target_hosted_jobs_qs(target).select_related("locked_version")
    if lock is not None:
        sessions_qs = sessions_qs.filter(locked_version=lock)
        jobs_qs = jobs_qs.filter(locked_version=lock)
    sessions = list(sessions_qs.order_by("created_at"))
    jobs = list(jobs_qs.order_by("created_at"))
    tr_qs = RlTrainingRun.no_workspace_objects.filter(
        organization=target.organization,
        target_key=target.run_target_key,
    )
    if lock is not None:
        eval_keys = [f"lock:{lock.id}"]
    elif all_locks and target.environment is not None:
        # Held-out results are stored per lock. A run's page keeps its results after an
        # unlock or a newer lock, so match every lock the environment has had.
        eval_keys = [f"env:{target.environment.id}"] + [
            f"lock:{lock_id}"
            for lock_id in HarnessLockedVersion.no_workspace_objects.filter(
                environment=target.environment
            ).values_list("id", flat=True)
        ]
    else:
        eval_keys = [target.target_key]
    eval_qs = RlEvaluation.no_workspace_objects.filter(
        OF_SHOWN_RUN,
        organization=target.organization,
        target_key__in=eval_keys,
    )
    if target.environment is None:
        if target.workspace is None:
            tr_qs = tr_qs.none()
            eval_qs = eval_qs.none()
        else:
            tr_qs = tr_qs.filter(workspace=target.workspace)
            eval_qs = eval_qs.filter(workspace=target.workspace)
    return _RunInputs(
        sessions=sessions,
        jobs=jobs,
        training_runs=list(tr_qs.order_by("-created_at")),
        evals=list(eval_qs.order_by("-created_at")),
        session_credits=rl_credits.session_credits(sessions),
        execution_credits=rl_credits.hosted_execution_credits(
            [ex for j in jobs for ex in j.scenario_executions.all()]
        ),
    )


def _fetch_workspace_run_inputs(
    locks_by_environment: dict[uuid.UUID, list[HarnessLockedVersion]],
) -> dict[uuid.UUID, _RunInputs]:
    """``_RunInputs`` of every environment in ``locks_by_environment`` (each one's locks,
    loaded with the environment), as _fetch_run_inputs gives them with ``all_locks``, read
    with one query per kind for all of them, so the cost does not grow with the count."""
    environments = {
        environment_id: locks[0].environment
        for environment_id, locks in locks_by_environment.items()
    }
    # Each read keeps only rows of the environment's own organization, as one target's does:
    # the query loads no other organization's rows, and each row is matched to its own.
    org_of = {eid: env.organization_id for eid, env in environments.items()}
    organizations = set(org_of.values())

    sessions_by_env: dict[uuid.UUID, list[RlSession]] = defaultdict(list)
    for s in (
        RlSession.no_workspace_objects.filter(
            OF_SHOWN_RUN,
            organization__in=organizations,
            test_evaluation__isnull=True,
            split=TaskSplit.TRAIN,
            locked_version__environment_id__in=environments.keys(),
        )
        .exclude(task="")
        .defer("moves", "first_message")
        .select_related("training_run", "locked_version")
        .order_by("created_at")
    ):
        lock = s.locked_version
        if lock is not None and s.organization_id == org_of[lock.environment_id]:
            sessions_by_env[lock.environment_id].append(s)

    jobs_by_env: dict[uuid.UUID, list[HostedHarnessJob]] = defaultdict(list)
    for j in (
        _train_hosted_jobs()
        .filter(
            organization__in=organizations,
            locked_version__environment_id__in=environments.keys(),
        )
        .select_related("locked_version")
        .order_by("created_at")
    ):
        environment_id = j.locked_version.environment_id
        if j.organization_id == org_of[environment_id]:
            jobs_by_env[environment_id].append(j)

    env_of_run_key = {f"env:{eid}": eid for eid in environments}
    training_runs_by_env: dict[uuid.UUID, list[RlTrainingRun]] = defaultdict(list)
    for tr in RlTrainingRun.no_workspace_objects.filter(
        organization__in=organizations, target_key__in=env_of_run_key.keys()
    ).order_by("-created_at"):
        environment_id = env_of_run_key[tr.target_key]
        if tr.organization_id == org_of[environment_id]:
            training_runs_by_env[environment_id].append(tr)

    # Held-out results are stored per lock: every lock the environment has had counts.
    env_of_eval_key = {
        **env_of_run_key,
        **{
            f"lock:{lock.id}": eid
            for eid, locks in locks_by_environment.items()
            for lock in locks
        },
    }
    evals_by_env: dict[uuid.UUID, list[RlEvaluation]] = defaultdict(list)
    for ev in RlEvaluation.no_workspace_objects.filter(
        OF_SHOWN_RUN,
        organization__in=organizations,
        target_key__in=env_of_eval_key.keys(),
    ).order_by("-created_at"):
        environment_id = env_of_eval_key[ev.target_key]
        if ev.organization_id == org_of[environment_id]:
            evals_by_env[environment_id].append(ev)

    all_sessions = [s for group in sessions_by_env.values() for s in group]
    all_executions = [
        ex
        for group in jobs_by_env.values()
        for j in group
        for ex in j.scenario_executions.all()
    ]
    session_credit_map = rl_credits.session_credits(all_sessions)
    exec_credit_map = rl_credits.hosted_execution_credits(all_executions)
    return {
        eid: _RunInputs(
            sessions=sessions_by_env[eid],
            jobs=jobs_by_env[eid],
            training_runs=training_runs_by_env[eid],
            evals=evals_by_env[eid],
            session_credits=session_credit_map,
            execution_credits=exec_credit_map,
        )
        for eid in environments
    }


def _entries_from(
    target: UiTarget, inputs: _RunInputs, lock: HarnessLockedVersion | None
) -> list[dict[str, Any]]:
    """The target's run rows, newest first, from what _fetch_run_inputs read."""
    sessions = inputs.sessions
    jobs = inputs.jobs
    training_runs = inputs.training_runs
    evals = inputs.evals
    session_credit_map = inputs.session_credits
    exec_credit_map = inputs.execution_credits
    sessions_by_tr: dict[uuid.UUID, list[RlSession]] = defaultdict(list)
    untagged_sessions: list[RlSession] = []
    for s in sessions:
        if s.training_run_id is not None:
            sessions_by_tr[s.training_run_id].append(s)
        else:
            untagged_sessions.append(s)

    jobs_by_tr: dict[uuid.UUID, list[HostedHarnessJob]] = defaultdict(list)
    standalone_jobs: list[HostedHarnessJob] = []
    for j in jobs:
        tr_id_raw = ((j.payload or {}).get("metadata") or {}).get("training_run_id")
        if tr_id_raw:
            try:
                jobs_by_tr[uuid.UUID(str(tr_id_raw))].append(j)
                continue
            except ValueError:
                pass
        standalone_jobs.append(j)

    evals_by_tr: dict[uuid.UUID, list[RlEvaluation]] = defaultdict(list)
    evals_by_job: dict[uuid.UUID, list[RlEvaluation]] = defaultdict(list)
    for ev in evals:
        if ev.training_run_id is not None:
            evals_by_tr[ev.training_run_id].append(ev)
        if ev.source_run_id is not None:
            evals_by_job[ev.source_run_id].append(ev)

    entries: list[dict[str, Any]] = []

    for tr in training_runs:
        tr_sessions = sessions_by_tr.get(tr.id, [])
        tr_jobs = jobs_by_tr.get(tr.id, [])
        if lock is not None and not (tr_sessions or tr_jobs):
            continue
        # The lock its first attempt was played on, session or hosted job; none before any attempt.
        tr_attempts: list[RlSession | HostedHarnessJob] = [*tr_sessions, *tr_jobs]
        first_attempt = min(tr_attempts, key=lambda a: a.created_at, default=None)
        first_lock = first_attempt.locked_version if first_attempt else None
        points = [_session_point(s) for s in tr_sessions]
        for j in tr_jobs:
            points.extend(_job_points(j))
        credit_values: list[Decimal | None] = [
            session_credit_map.get(s.id)
            for s in tr_sessions
            if _session_point(s).finished
        ]
        for j in tr_jobs:
            credit_values.extend(
                exec_credit_map.get(ex.id)
                for ex in j.scenario_executions.all()
                if getattr(ex, "receipt", None) is not None
            )
        total_credits, credits_partial = rl_credits.sum_credits(credit_values)
        credits_str = rl_credits.format_credits(total_credits)
        entries.append(
            {
                "run_ref": f"tr_{tr.id}",
                "kind": "labelled",
                "trains": tr.trains,
                "name": tr.name,
                "state": tr.state,
                "lock": lock_ref(first_lock),
                "last_checkpoint": tr.last_checkpoint or None,
                "points": points,
                "credits": credits_str,
                "credits_partial": credits_partial,
                "evals": evals_by_tr.get(tr.id, []),
                "started_at": tr.created_at,
                "ended_at": tr.finished_at,
                "training_run": tr,
                "hosted_job": None,
                "sessions": tr_sessions,
            }
        )

    for j in standalone_jobs:
        points = _job_points(j)
        metadata = (j.payload or {}).get("metadata") or {}
        credit_values = [
            exec_credit_map.get(ex.id)
            for ex in j.scenario_executions.all()
            if getattr(ex, "receipt", None) is not None
        ]
        total_credits, credits_partial = rl_credits.sum_credits(credit_values)
        credits_str = rl_credits.format_credits(total_credits)
        entries.append(
            {
                "run_ref": f"hr_{j.id}",
                "kind": "hosted",
                "trains": "agent",
                "name": f"run {str(j.id)[:4]}",
                "state": _job_ui_state(j.state),
                "lock": lock_ref(j.locked_version),
                "last_checkpoint": metadata.get("checkpoint") or None,
                "points": points,
                "credits": credits_str,
                "credits_partial": credits_partial,
                "evals": evals_by_job.get(j.id, []),
                "started_at": j.created_at,
                "ended_at": j.updated_at
                if _job_ui_state(j.state) != "running"
                else None,
                "training_run": None,
                "hosted_job": j,
                "sessions": [],
            }
        )

    if untagged_sessions:
        points = [_session_point(s) for s in untagged_sessions]
        credit_values = [
            session_credit_map.get(s.id)
            for s in untagged_sessions
            if _session_point(s).finished
        ]
        total_credits, credits_partial = rl_credits.sum_credits(credit_values)
        credits_str = rl_credits.format_credits(total_credits)
        any_live = any(s.state in rl_sessions.LIVE_STATES for s in untagged_sessions)
        entries.append(
            {
                "run_ref": "untagged",
                "kind": "untagged",
                "trains": "model",
                "name": "Untagged attempts",
                "state": "running" if any_live else "finished",
                "lock": lock_ref(untagged_sessions[0].locked_version),
                "last_checkpoint": None,
                "points": points,
                "credits": credits_str,
                "credits_partial": credits_partial,
                "evals": [],
                "started_at": untagged_sessions[0].created_at,
                "ended_at": None,
                "training_run": None,
                "hosted_job": None,
                "sessions": untagged_sessions,
            }
        )

    entries.sort(key=lambda e: e["started_at"], reverse=True)

    # Each run is compared with the one started just before it with the same kind on the
    # same lock. A ready release has no lock; a built run with no attempt yet has none.
    latest: dict[tuple[str, str | None], dict[str, Any]] = {}
    for entry in reversed(entries):
        lock_id = entry["lock"]["id"] if entry["lock"] else None
        entry["compare_with"] = None
        if entry["kind"] == "untagged" or not (lock_id or target.environment is None):
            continue
        previous = latest.get((entry["trains"], lock_id))
        if previous is not None:
            entry["compare_with"] = {
                "run_ref": previous["run_ref"],
                "name": previous["name"],
                "basis": "previous",
                "lock_id": lock_id,
            }
        latest[(entry["trains"], lock_id)] = entry

    for entry in entries:
        pts: list[_AttemptPoint] = entry["points"]
        attempts = len(pts)
        scored = sum(1 for p in pts if p.scored)
        passed = sum(1 for p in pts if p.passed)
        pass_rate_val = pass_rate(passed, scored)
        by_round = _by_round_points(pts)
        round_rows = [r for r in by_round if r["round"] is not None]
        trend_source = round_rows if round_rows else by_round
        trend = [
            r["pass_rate"] for r in trend_source[-10:] if r["pass_rate"] is not None
        ]

        entry["attempts"] = attempts
        entry["scored"] = scored
        entry["passed"] = passed
        entry["not_scored"] = not_scored(
            attempts, scored, sum(1 for p in pts if p.running)
        )
        entry["training_pass_rate"] = pass_rate_val
        entry["rounds"] = len(round_rows)
        entry["trend"] = trend
        entry["by_round"] = by_round

    return entries


def _run_rows(entries: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A page's rows. Held-out results are read here, not in _entries_from, because a
    summary reads the evaluation's trials: only a page's rows pay for it. Each evaluation
    is summarised once in batch, and the reward versions of the page's held-out trials are
    read together, the same ones Compare names."""
    page_evals = [ev for e in entries for ev in e["evals"]]
    views = rl_evaluations.evaluation_views(page_evals)

    def view_of(ev: RlEvaluation) -> dict[str, Any]:
        return views[ev.id]

    completed = [_completed_held_out(e["evals"], view_of=view_of) for e in entries]
    held_out_versions = _held_out_versions([c[2] if c else None for c in completed])
    return [
        _run_row(e, view_of, _named_versions(e["points"]) | held_out)
        for e, held_out in zip(entries, held_out_versions, strict=True)
    ]


def _run_row(
    e: dict[str, Any],
    view_of: Callable[[RlEvaluation], dict[str, Any]],
    reward_versions: set[str],
) -> dict[str, Any]:
    latest = e["evals"][0] if e["evals"] else None
    return {
        "run_ref": e["run_ref"],
        "kind": e["kind"],
        "trains": e["trains"],
        "name": e["name"],
        "state": e["state"],
        "lock": e["lock"],
        "rounds": e["rounds"],
        "last_checkpoint": e["last_checkpoint"],
        "attempts": e["attempts"],
        "scored": e["scored"],
        "passed": e["passed"],
        "not_scored": e["not_scored"],
        "training_pass_rate": e["training_pass_rate"],
        "trend": e["trend"],
        "credits": e["credits"],
        "credits_partial": e["credits_partial"],
        "held_out": _eval_summary(latest, view_of(latest)) if latest else None,
        "reward_versions": sorted(reward_versions),
        "compare_with": e["compare_with"],
        "started_at": e["started_at"].isoformat(),
        "ended_at": e["ended_at"].isoformat() if e["ended_at"] else None,
    }


def _lock_of(target: UiTarget, lock_id: uuid.UUID) -> HarnessLockedVersion:
    """One of the environment's locks, active or not. A ready release has none."""
    lock = None
    if target.environment is not None:
        lock = HarnessLockedVersion.no_workspace_objects.filter(
            id=lock_id, environment=target.environment
        ).first()
    if lock is None:
        raise _refuse("lock_not_found", "No such lock on this environment.", 404)
    return lock


def list_runs(
    request,
    target: UiTarget,
    *,
    lock_id: uuid.UUID | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    lock = _lock_of(target, lock_id) if lock_id is not None else None
    entries = _build_run_entries(target, lock=lock, all_locks=lock is None)
    # The untagged bucket heads page 1 whatever its oldest attempt's date, so it never
    # sinks to a later page; the named runs keep their newest-first order after it. The
    # sort is stable, so only the bucket moves.
    entries.sort(key=lambda e: e["kind"] != "untagged")
    paged = paginate_items(entries, page, page_size)
    paged["named_count"] = sum(1 for e in entries if e["kind"] != "untagged")
    if target.suite_release is not None:
        paged["environment_name"] = (
            ready_names([target.suite_release.id]).get(target.suite_release.id)
            or target.suite_release.name
        )
    elif target.environment is not None:
        paged["environment_name"] = target.env_name
    paged["results"] = _run_rows(paged["results"])
    return paged


def list_locks(request, environment_id: uuid.UUID) -> dict[str, Any]:
    """Every lock the environment has had, newest first: each one's runs are
    ``runs/?lock=<id>``."""
    environment = rl_sessions.rl_environments(request).filter(id=environment_id).first()
    if environment is None:
        raise _refuse("environment_not_found", "No such environment.", 404)
    locks = HarnessLockedVersion.no_workspace_objects.filter(
        environment=environment
    ).order_by("-locked_at")
    current = default_pair(environment)
    return {
        "results": [
            {**(lock_ref(lock) or {}), **lock_drift(lock, environment, current)}
            for lock in locks
        ]
    }


def _request_workspace(request):
    return (
        rl_sessions.request_workspace(request)
        or get_current_workspace()
        or getattr(getattr(request, "org_api_key", None), "workspace", None)
    )


def _ready_workspace_rows(
    request, org: Any, workspace: Any
) -> list[tuple[datetime, dict[str, Any], dict[str, Any] | None]]:
    """Workspace-scoped runs and untagged train sessions for active ready releases."""
    if org is None or workspace is None or rl_sessions.bound_environment_id(request):
        return []
    scope = {"organization": org, "workspace": workspace}
    runs_by_suite: dict[uuid.UUID, list[RlTrainingRun]] = defaultdict(list)
    for tr in RlTrainingRun.no_workspace_objects.filter(
        **scope, environment__isnull=True, target_key__startswith="release:"
    ).order_by("-created_at"):
        sid = tr.suite_release_id
        if sid is None:
            try:
                sid = uuid.UUID(tr.target_key.removeprefix("release:"))
            except ValueError:
                continue
        runs_by_suite[sid].append(tr)
    sessions_by_suite: dict[uuid.UUID, list[RlSession]] = defaultdict(list)
    s_qs = RlSession.no_workspace_objects.filter(
        OF_SHOWN_RUN,
        **scope,
        locked_version__isnull=True,
        suite_release__isnull=False,
        test_evaluation__isnull=True,
        split=TaskSplit.TRAIN,
    )
    for s in (
        s_qs.exclude(task="")
        .defer("moves", "first_message")
        .select_related("training_run")
        .order_by("created_at")
    ):
        if s.suite_release_id is not None:
            sessions_by_suite[s.suite_release_id].append(s)
    cands = runs_by_suite.keys() | sessions_by_suite.keys()
    if not cands:
        return []
    visible: dict[uuid.UUID, Any] = {}
    withheld: dict[uuid.UUID, Any] = {}
    for s in rl_sessions.ready_suites(include_withheld=True):
        if s.id in cands:
            (withheld if rl_sessions.is_ready_withheld(s) else visible)[s.id] = s
    # Match rl_ready.ready_access_release: withheld stays visible with any live session.
    if withheld:
        live_qs = RlSession.no_workspace_objects.filter(
            suite_release_id__in=withheld,
            locked_version__isnull=True,
            test_evaluation__isnull=True,
            state__in=rl_sessions.LIVE_STATES,
        )
        live = rl_sessions.rl_scope(
            request, live_qs, "locked_version__environment_id"
        ).values_list("suite_release_id", flat=True)
        visible.update({sid: withheld[sid] for sid in set(live)})
    rem = cands - visible.keys()
    if rem and getattr(settings, "RL_BYO_CORPORA", False):
        visible.update(
            {s.id: s for s in rl_corpora.byo_corpus_suites(org) if s.id in rem}
        )
    if not visible:
        return []
    eval_keys = {f"release:{sid}": sid for sid in visible}
    evals_by_suite: dict[uuid.UUID, list[RlEvaluation]] = defaultdict(list)
    for ev in RlEvaluation.no_workspace_objects.filter(
        OF_SHOWN_RUN, **scope, target_key__in=eval_keys
    ).order_by("-created_at"):
        evals_by_suite[eval_keys[ev.target_key]].append(ev)
    names = ready_names(visible)
    credits = rl_credits.session_credits(
        [s for sid in visible for s in sessions_by_suite[sid]]
    )
    rows: list[tuple[datetime, dict[str, Any], dict[str, Any] | None]] = []
    for sid, suite in visible.items():
        name, key = names.get(sid) or suite.name, f"release:{sid}"
        target = UiTarget(
            organization=org,
            workspace=workspace,
            environment=None,
            lock=None,
            suite_release=suite,
            env_name=name,
            target_key=key,
            run_target_key=key,
            roster={},
        )
        shown = {
            "environment_id": None,
            "suite_release_id": str(sid),
            "environment_name": name,
            "active_lock": None,
        }
        ready_inputs = _RunInputs(
            sessions=sessions_by_suite[sid],
            jobs=[],
            training_runs=runs_by_suite[sid],
            evals=evals_by_suite[sid],
            session_credits=credits,
            execution_credits={},
        )
        rows.extend(
            (e["started_at"], shown, e)
            for e in _entries_from(target, ready_inputs, None)
        )
    return rows


_WorkspaceRow = tuple[dict[str, Any], dict[str, Any] | None]

_RUN_FILTERS = (
    "search",
    "environment_id",
    "suite_release_id",
    "status",
    "trains",
    "started_after",
    "started_before",
)
_ENVIRONMENT_FILTERS = {"search", "environment_id", "suite_release_id"}


def _run_filters(query: Mapping[str, Any] | None) -> dict[str, Any]:
    """The filters a query turns on; a blank ``search`` is none."""
    found = {name: (query or {}).get(name) for name in _RUN_FILTERS}
    if isinstance(found["search"], str):
        found["search"] = found["search"].strip().casefold()
    return {name: value for name, value in found.items() if value not in (None, "")}


def _row_matches(
    shown: dict[str, Any], entry: dict[str, Any] | None, filters: dict[str, Any]
) -> bool:
    """Whether a row passes every filter. An environment with no run passes only
    _ENVIRONMENT_FILTERS."""
    search = filters.get("search")
    names = [shown["environment_name"], *([entry["name"]] if entry else [])]
    if search and not any(search in name.casefold() for name in names):
        return False
    for key in ("environment_id", "suite_release_id"):
        if key in filters and shown[key] != str(filters[key]):
            return False
    if entry is None:
        return filters.keys() <= _ENVIRONMENT_FILTERS
    if "status" in filters and entry["state"] != filters["status"]:
        return False
    if "trains" in filters and entry["trains"] != filters["trains"]:
        return False
    if "started_after" in filters and entry["started_at"] < filters["started_after"]:
        return False
    if "started_before" in filters and entry["started_at"] >= filters["started_before"]:
        return False
    return True


def _listed_environments(
    rows: list[tuple[dict[str, Any], dict[str, Any] | None]],
) -> list[dict[str, Any]]:
    """Each environment of the unfiltered list once, by name: the Environment filter."""
    found: dict[tuple[str | None, str | None], dict[str, Any]] = {}
    for shown, _ in rows:
        found.setdefault(
            (shown["environment_id"], shown["suite_release_id"]),
            {
                "environment_id": shown["environment_id"],
                "suite_release_id": shown["suite_release_id"],
                "name": shown["environment_name"],
            },
        )
    return sorted(
        found.values(),
        key=lambda one: (
            one["name"].casefold(),
            one["environment_id"] or one["suite_release_id"],
        ),
    )


def _environment_key(shown: dict[str, Any]) -> tuple[str | None, str | None]:
    return shown["environment_id"], shown["suite_release_id"]


def _named_rows(rows: list[_WorkspaceRow]) -> list[_WorkspaceRow]:
    return [row for row in rows if row[1] and row[1]["kind"] != "untagged"]


def _runs_per_environment(rows: list[_WorkspaceRow]) -> Counter:
    return Counter(_environment_key(shown) for shown, _ in _named_rows(rows))


def _deletable_runs(rows: list[_WorkspaceRow]) -> list[RlTrainingRun]:
    return [
        entry["training_run"]
        for _, entry in rows
        if entry
        and entry["kind"] == "labelled"
        and entry["state"] != "running"
        and not any(
            ev.state in rl_evaluations.UNFINISHED_STATES for ev in entry["evals"]
        )
    ]


def _latest_held_out_rate(entry: dict[str, Any]) -> float | None:
    evals = entry["evals"]
    return rl_evaluations.held_out_pass_rate(evals[0]) if evals else None


_RUN_SORT_VALUES: dict[str, Callable[[dict[str, Any]], Any]] = {
    "name": lambda entry: entry["name"].casefold(),
    "started_at": lambda entry: entry["started_at"],
    "attempts": lambda entry: entry["attempts"],
    "training_pass_rate": lambda entry: entry["training_pass_rate"],
    "held_out": _latest_held_out_rate,
    "status": lambda entry: entry["state"],
}
RUN_ORDERINGS = [f"{sign}{field}" for field in _RUN_SORT_VALUES for sign in ("", "-")]


def _ordered(rows: list[_WorkspaceRow], ordering: str) -> list[_WorkspaceRow]:
    sort_value = _RUN_SORT_VALUES[ordering.removeprefix("-")]
    valued: list[tuple[Any, _WorkspaceRow]] = [
        (sort_value(row[1]) if row[1] else None, row) for row in rows
    ]
    present = [pair for pair in valued if pair[0] is not None]
    present.sort(key=lambda pair: pair[0], reverse=ordering.startswith("-"))
    unscored = [row for value, row in valued if value is None and row[1]]
    without_run = [row for row in rows if not row[1]]
    return [row for _, row in present] + unscored + without_run


def list_workspace_runs(
    request,
    *,
    page: int = 1,
    page_size: int = 50,
    query: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """The runs of every built environment and active ready release of the caller's
    workspace, newest first. An environment with no run yet is one row with ``run`` null,
    dated by its latest lock, or by its creation when it was never locked (``active_lock``
    null too); unused ready releases are omitted. ``query`` filters the rows (see
    _row_matches); ``environments`` lists every environment whatever the filters or page.

    Cost: a fixed number of queries however many environments or finished held-out
    results the workspace has: held-out summaries are batched per page via
    ``rl_evaluations.evaluation_views`` (trials, exposure counts, and in-flight counts
    when any policy-only evaluation is running), plus one batched read for the reward
    versions of the page's held-out trials (see _held_out_versions). The runs of every
    ever-locked environment are read together, one query per kind, then grouped, sorted
    and paged in memory; a never-locked one has no run, since a run needs a lock. Only
    the page's runs become rows, so only they summarise a held-out result, unless sorted
    by held_out."""
    rows, matching = _workspace_rows(request, query)
    ordering = (query or {}).get("ordering")
    paged = paginate_items(
        _ordered(matching, ordering) if ordering else matching, page, page_size
    )
    run_counts = _runs_per_environment(rows)
    states = Counter(entry["state"] for _, entry in _named_rows(rows) if entry)
    matching_counts = _runs_per_environment(matching)
    runs = _run_rows([entry for _, entry in paged["results"] if entry is not None])
    return {
        **paged,
        "status_counts": {state: states[state] for state in RlTrainingRun.State.values},
        "named_count": matching_counts.total(),
        "deletable_count": len(_deletable_runs(matching)),
        "environments": [
            {**one, "run_count": run_counts[_environment_key(one)]}
            for one in _listed_environments(rows)
        ],
        "results": [
            {
                **shown,
                "environment_run_count": matching_counts[_environment_key(shown)],
                "run": runs.pop(0) if entry is not None else None,
            }
            for shown, entry in paged["results"]
        ],
    }


def delete_workspace_runs(
    request,
    *,
    run_refs: list[str],
    select_all: bool,
    expected_count: int | None,
    filters: Mapping[str, Any],
) -> dict[str, int]:
    _, matching = _workspace_rows(request, filters)
    named = set(run_refs)
    chosen = [
        row
        for row in matching
        if row[1] and (row[1]["run_ref"] in named) is not select_all
    ]
    deletable = _deletable_runs(chosen)
    if select_all and len(deletable) != expected_count:
        raise HostedHarnessError(
            "runs_changed",
            "The runs on this list changed, so none were deleted. Check the list and try again.",
            status_code=409,
        )
    now = timezone.now()
    candidate_ids = sorted(run.id for run in deletable)
    with transaction.atomic():
        if candidate_ids:
            # Lock rows in deterministic id order first, then re-read unfinished
            # evaluations in a second query so READ COMMITTED sees any evaluation
            # committed while waiting on the row lock.
            locked_runs = list(
                RlTrainingRun.no_workspace_objects.select_for_update()
                .filter(id__in=candidate_ids, deleted=False)
                .order_by("id")
            )
            locked_ids = [run.id for run in locked_runs]
            busy_ids = set(
                RlEvaluation.no_workspace_objects.filter(
                    training_run_id__in=locked_ids,
                    state__in=rl_evaluations.UNFINISHED_STATES,
                ).values_list("training_run_id", flat=True)
            )
            deletable_ids = [
                run.id
                for run in locked_runs
                if run.state != RlTrainingRun.State.RUNNING and run.id not in busy_ids
            ]
            if select_all and len(deletable_ids) != expected_count:
                raise HostedHarnessError(
                    "runs_changed",
                    "The runs on this list changed, so none were deleted. Check the list and try again.",
                    status_code=409,
                )
            deleted = (
                RlTrainingRun.no_workspace_objects.filter(id__in=deletable_ids).update(
                    deleted=True, deleted_at=now, updated_at=now
                )
                if deletable_ids
                else 0
            )
        else:
            deleted = 0
    asked = len(chosen) if select_all else len(named)
    return {"deleted": deleted, "skipped": asked - deleted}


def _workspace_rows(
    request, query: Mapping[str, Any] | None
) -> tuple[list[_WorkspaceRow], list[_WorkspaceRow]]:
    org, workspace = (
        rl_sessions.request_organization(request),
        _request_workspace(request),
    )
    if org is None:
        return [], []
    locks_by_environment: dict[uuid.UUID, list[HarnessLockedVersion]] = defaultdict(
        list
    )
    for lock in (
        HarnessLockedVersion.no_workspace_objects.filter(
            environment__in=rl_sessions.rl_environments(request)
        )
        .select_related(
            "environment",
            "environment__organization",
            "environment__workspace",
        )
        .order_by("-locked_at")
    ):
        locks_by_environment[lock.environment_id].append(lock)

    inputs = _fetch_workspace_run_inputs(locks_by_environment)
    # (date, environment fields, run entry or None), turned into rows once paged.
    dated_rows: list[tuple[datetime, dict[str, Any], dict[str, Any] | None]] = []
    for locks in locks_by_environment.values():
        environment = locks[0].environment
        active = next((lock for lock in locks if lock.unlocked_at is None), None)
        # Reading runs needs the target's keys only, not the lock's roster.
        target = _environment_target(environment, active)
        shown = {
            "environment_id": str(environment.id),
            "suite_release_id": None,
            "environment_name": target.env_name,
            "active_lock": lock_ref(active),
        }
        # The same rows as the environment's own runs list.
        entries = _entries_from(target, inputs[environment.id], None)
        for e in entries:
            dated_rows.append((e["started_at"], shown, e))
        if not entries:
            dated_rows.append((locks[0].locked_at, shown, None))

    # Never-locked rows follow the Environments list, so benchmark jobs and finished
    # adaptations stay hidden here too.
    for environment in (
        rl_sessions.rl_environments(request)
        .filter(LISTED, environment_version__isnull=False)
        .exclude(id__in=locks_by_environment.keys())
    ):
        dated_rows.append(
            (
                environment.created_at,
                {
                    "environment_id": str(environment.id),
                    "suite_release_id": None,
                    "environment_name": environment_name(environment),
                    "active_lock": None,
                },
                None,
            )
        )

    dated_rows.extend(_ready_workspace_rows(request, org, workspace))
    dated_rows.sort(key=lambda dated: dated[0], reverse=True)
    rows = [(shown, entry) for _, shown, entry in dated_rows]
    # Filters are applied to the rows already read, so they cost no query.
    filters = _run_filters(query)
    matching = [row for row in rows if _row_matches(*row, filters)] if filters else rows
    return rows, matching


def _find_entry(entries: list[dict[str, Any]], run_ref: str) -> dict[str, Any]:
    for entry in entries:
        if entry["run_ref"] == run_ref:
            return entry
    raise _refuse("run_not_found", f"No run '{run_ref}'.", 404)


def get_run(request, target: UiTarget, run_ref: str) -> dict[str, Any]:
    entries = _build_run_entries(target, all_locks=True)
    e = _find_entry(entries, run_ref)
    eval_views = rl_evaluations.evaluation_views(e["evals"])
    return {
        "run_ref": e["run_ref"],
        "kind": e["kind"],
        "trains": e["trains"],
        "name": e["name"],
        "state": e["state"],
        "lock": e["lock"],
        "tiles": {
            "training_pass_rate": e["training_pass_rate"],
            "attempts": e["attempts"],
            "not_scored": e["not_scored"],
            "credits": e["credits"],
            "credits_partial": e["credits_partial"],
        },
        "by_round": e["by_round"],
        "held_out": [
            {
                "evaluation_id": str(ev.id),
                "lock": _eval_lock_id(ev),
                "checkpoint": ev.checkpoint_id,
                "state": _eval_ui_state(ev.state),
                "pass_rate": view["pass_rate"],
                "ci95": view["pass_rate_wilson_95"],
                "coverage_too_low": view["coverage_too_low"],
                "harnesses": view.get("harnesses") or [],
                "per_harness": view.get("per_harness"),
            }
            for ev in e["evals"]
            for view in (eval_views[ev.id],)
        ],
    }


def list_held_out(
    request,
    target: UiTarget,
    *,
    run_ref: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> dict[str, Any]:
    qs = RlEvaluation.no_workspace_objects.filter(
        OF_SHOWN_RUN,
        organization=target.organization,
        target_key=target.target_key,
    )
    if target.environment is None:
        qs = (
            qs.none()
            if target.workspace is None
            else qs.filter(workspace=target.workspace)
        )
    qs = qs.order_by("-created_at")
    if run_ref:
        entries = _build_run_entries(target)
        entry = _find_entry(entries, run_ref)
        if entry["training_run"] is not None:
            qs = qs.filter(training_run=entry["training_run"])
        elif entry["hosted_job"] is not None:
            qs = qs.filter(source_run=entry["hosted_job"])
        else:
            qs = qs.none()
    count, page, page_size, page_evals = paginate_queryset(qs, page, page_size)
    views = rl_evaluations.evaluation_views(page_evals)
    return {
        "count": count,
        "page": page,
        "page_size": page_size,
        "results": [
            held_out_view(ev, run_ref=run_ref, view=views[ev.id]) for ev in page_evals
        ],
    }


def get_held_out(request, target: UiTarget, evaluation_id: uuid.UUID) -> dict[str, Any]:
    qs = RlEvaluation.no_workspace_objects.filter(
        OF_SHOWN_RUN,
        id=evaluation_id,
        organization=target.organization,
        target_key=target.target_key,
    )
    if target.environment is None:
        qs = (
            qs.none()
            if target.workspace is None
            else qs.filter(workspace=target.workspace)
        )
    ev = qs.first()
    if ev is None:
        raise _refuse("evaluation_not_found", "No such held-out evaluation.", 404)
    return held_out_view(ev)


def _entry_api_key(entry: dict[str, Any], *, organization: Any) -> OrgApiKey | None:
    if entry["training_run"] is not None:
        key: OrgApiKey | None = entry["training_run"].api_key
        return key
    if entry["hosted_job"] is not None:
        key_id = ((entry["hosted_job"].payload or {}).get("metadata") or {}).get(
            "rl_api_key_id"
        )
        if key_id:
            return OrgApiKey.no_workspace_objects.filter(
                id=key_id, organization=organization
            ).first()
    if entry["sessions"]:
        session_key: OrgApiKey | None = entry["sessions"][-1].api_key
        return session_key
    return None


def _is_active_key(key: OrgApiKey | None) -> bool:
    if key is None or not key.enabled or key.deleted:
        return False
    return key.expires_at is None or key.expires_at > timezone.now()


def _completed_held_out(
    evals: list[RlEvaluation],
    *,
    checkpoint: str | None = None,
    view_of: Callable[[RlEvaluation], dict[str, Any]] | None = None,
) -> tuple[dict[str, Any], int, RlEvaluation] | None:
    for ev in evals:
        if checkpoint is not None and ev.checkpoint_id != checkpoint:
            continue
        if ev.state != RlEvaluation.State.COMPLETED:
            continue
        view = (view_of or rl_evaluations.evaluation_view)(ev)
        if view["pass_rate"] is None:
            continue
        return (
            {
                "checkpoint": ev.checkpoint_id,
                "pass_rate": view["pass_rate"],
                "ci95": view["pass_rate_wilson_95"],
            },
            int(view["graded"]),
            ev,
        )
    return None


def start_held_out(request, target: UiTarget, body: dict[str, Any]) -> dict[str, Any]:
    trains = body["trains"]
    run_ref = body.get("run_ref") or None
    entries = _build_run_entries(target)

    training_run_obj = None
    source_run_obj = None
    run_key = None
    if run_ref is not None:
        entry = _find_entry(entries, run_ref)
        if entry["state"] == "cancelled":
            raise _refuse(
                "run_cancelled",
                "Cannot start held-out evaluation for a cancelled run.",
                409,
            )
        if entry["trains"] != trains:
            raise _refuse(
                "compare_mixed",
                f"Run '{run_ref}' trains {entry['trains']}, not {trains}.",
                400,
            )
        training_run_obj = entry["training_run"]
        source_run_obj = entry["hosted_job"]
        run_key = _entry_api_key(entry, organization=target.organization)
    else:
        matching = [e for e in entries if e["trains"] == trains]
        for entry in matching:
            candidate = _entry_api_key(entry, organization=target.organization)
            if _is_active_key(candidate):
                run_key = candidate
                break
            if run_key is None and candidate is not None:
                run_key = candidate

    if not _is_active_key(run_key):
        raise _refuse(
            "run_key_revoked",
            "Start it from your trainer.",
            409,
        )

    mode = (
        rl_evaluations.HOSTED_AGENT if trains == "agent" else rl_evaluations.POLICY_ONLY
    )
    eval_body: dict[str, Any] = {
        "env_name": target.env_name,
        "checkpoint_id": body["checkpoint"],
        "mode": mode,
        "policy": body["policy"],
        "trials": body.get("trials", 1),
    }
    if body.get("agent_prompt"):
        eval_body["agent_prompt"] = body["agent_prompt"]
    if body.get("harness"):
        eval_body["harness"] = body["harness"]

    ev, _ = rl_evaluations.start_evaluation(
        eval_body,
        organization=target.organization,
        workspace=target.workspace,
        api_key=run_key,
        started_by=request.user,
        training_run=training_run_obj,
        source_run=source_run_obj,
        auto_started=False,
        env_name=target.env_name,
        lock=target.lock,
        suite_release=target.suite_release,
        request=request,
    )
    return held_out_view(ev, run_ref=run_ref)


def _scenario_stats(
    points: list[_AttemptPoint],
) -> dict[str, tuple[int, int]]:
    by_scenario: dict[str, list[_AttemptPoint]] = defaultdict(list)
    for p in points:
        if p.scenario:
            by_scenario[p.scenario].append(p)
    stats: dict[str, tuple[int, int]] = {}
    for scenario, grp in by_scenario.items():
        scored = sum(1 for p in grp if p.scored)
        passed = sum(1 for p in grp if p.passed)
        stats[scenario] = (scored, passed)
    return stats


def _scenario_title_map(target: UiTarget) -> dict[str, str]:
    if target.environment is None:
        return {}
    from simulate.models import HostedHarnessScenario

    return {
        s.scenario_key: s.name or s.scenario_key
        for s in HostedHarnessScenario.no_workspace_objects.filter(
            job=target.environment
        )
    }


_MIN_SCORED_TO_CALL = 3
_MIN_DELTA_TO_CALL = 0.10


def _call(
    delta: float | None, baseline_scored: int, target_scored: int
) -> tuple[str, str | None]:
    """One check for every compared score: a change of 10 points or more, with at least
    three scored on each side, is a call; anything less is not enough to tell, with why."""
    if (
        delta is None
        or baseline_scored < _MIN_SCORED_TO_CALL
        or target_scored < _MIN_SCORED_TO_CALL
    ):
        return "not enough to tell", "too_few_scored"
    if abs(delta) < _MIN_DELTA_TO_CALL:
        return "not enough to tell", "change_too_small"
    return ("improved" if delta > 0 else "worse"), None


def _verdict(delta: float | None, baseline_scored: int, target_scored: int) -> str:
    return _call(delta, baseline_scored, target_scored)[0]


def compare_runs(
    request,
    target: UiTarget,
    *,
    runs_param: str | None = None,
    checkpoints_param: str | None = None,
    run_param: str | None = None,
    lock_id: uuid.UUID | None = None,
) -> dict[str, Any]:
    """``lock_id`` compares on that lock, active or not: its attempts, held-out scores and
    scenarios only. Without it the active lock is used, as before."""
    refs = [r.strip() for r in (runs_param or "").split(",") if r.strip()]
    if lock_id is not None:
        lock = _lock_of(target, lock_id)
        if target.lock is None or target.lock.id != lock.id:
            target = replace(
                target,
                lock=lock,
                target_key=f"lock:{lock.id}",
                roster=rl_sessions.locked_version_splits(lock.id).splits,
            )
        entries = _build_run_entries(target, lock=lock)
    else:
        inputs = _fetch_run_inputs(target, None, False)
        all_entries = _entries_from(target, inputs, None)
        # Runs first played on different locks share no lock to compare on.
        first_locks = {
            e["lock"]["id"] for e in all_entries if e["run_ref"] in refs and e["lock"]
        }
        if len(first_locks) > 1:
            raise _refuse(
                "runs_on_different_locks",
                "These runs were played on different locks. Compare runs of one lock.",
                400,
            )
        if target.environment is not None and target.lock is None:
            raise _not_locked()
        if target.lock is not None:
            active_lock_id = target.lock.id
            active_inputs = replace(
                inputs,
                sessions=[
                    s for s in inputs.sessions if s.locked_version_id == active_lock_id
                ],
                jobs=[j for j in inputs.jobs if j.locked_version_id == active_lock_id],
            )
            entries = _entries_from(target, active_inputs, None)
        else:
            entries = all_entries

    compared: list[dict[str, Any]] = []
    if checkpoints_param:
        ckpts = [c.strip() for c in checkpoints_param.split(",") if c.strip()]
        if len(ckpts) < 2 or len(ckpts) > 5 or not run_param:
            raise _refuse(
                "compare_invalid",
                "Provide 2 to 5 checkpoints and a run parameter.",
                400,
            )
        entry = _find_entry(entries, run_param)
        if entry["kind"] != "labelled":
            raise _refuse(
                "compare_invalid",
                "Checkpoint comparison requires a labelled training run.",
                400,
            )
        for ckpt in ckpts:
            pts = [p for p in entry["points"] if p.checkpoint == ckpt]
            scored = sum(1 for p in pts if p.scored)
            passed = sum(1 for p in pts if p.passed)
            completed_ho = _completed_held_out(entry["evals"], checkpoint=ckpt)
            held_out = completed_ho[0] if completed_ho is not None else None
            held_out_graded = completed_ho[1] if completed_ho is not None else 0
            compared.append(
                {
                    "run_ref": ckpt,
                    "name": ckpt,
                    "held_out": held_out,
                    "held_out_graded": held_out_graded,
                    "training_pass_rate": round(passed / scored, 4)
                    if scored > 0
                    else None,
                    "training_scored": scored,
                    "points": pts,
                    "held_out_eval": completed_ho[2] if completed_ho else None,
                }
            )
    else:
        if len(refs) < 2 or len(refs) > 5:
            raise _refuse("compare_invalid", "Provide 2 to 5 runs to compare.", 400)
        selected = [_find_entry(entries, ref) for ref in refs]
        kinds = {e["trains"] for e in selected}
        if len(kinds) > 1:
            raise _refuse(
                "compare_mixed",
                "Cannot compare model runs with agent runs.",
                400,
            )
        for e in selected:
            completed_ho = _completed_held_out(e["evals"])
            held_out = completed_ho[0] if completed_ho is not None else None
            held_out_graded = completed_ho[1] if completed_ho is not None else 0
            compared.append(
                {
                    "run_ref": e["run_ref"],
                    "name": e["name"],
                    "held_out": held_out,
                    "held_out_graded": held_out_graded,
                    "training_pass_rate": e["training_pass_rate"],
                    "training_scored": e["scored"],
                    "points": e["points"],
                    "held_out_eval": completed_ho[2] if completed_ho else None,
                }
            )

    baseline = compared[0]
    target_item = compared[-1]
    base_tr = baseline["training_pass_rate"]
    tgt_tr = target_item["training_pass_rate"]
    training_delta = (
        round(tgt_tr - base_tr, 4)
        if base_tr is not None and tgt_tr is not None
        else None
    )

    def differ(versions: list[set[str]]) -> bool:
        # A run that names none (nothing scored, or scored before attempts named one)
        # differs from none.
        return len({frozenset(one) for one in versions if one}) > 1

    training_versions = [_named_versions(c["points"]) for c in compared]
    held_out_versions = _held_out_versions([c["held_out_eval"] for c in compared])
    # Rewards scored under different definitions are not compared: no call is made on
    # the basis they differ on, training or held-out. The call is first against last, so
    # a run between them does not hold it back.
    training_differs = differ([training_versions[0], training_versions[-1]])
    held_out_differs = differ([held_out_versions[0], held_out_versions[-1]])

    def called(differs: bool, *scores) -> dict[str, str | None]:
        if differs:
            return {"verdict": None, "verdict_reason": "reward_versions_differ"}
        verdict, reason = _call(*scores)
        return {"verdict": verdict, "verdict_reason": reason}

    # The training row's own delta and call, the same check as held-out, whichever basis
    # the headline takes.
    training = {
        "delta": training_delta,
        **called(
            training_differs,
            training_delta,
            baseline["training_scored"],
            target_item["training_scored"],
        ),
    }
    base_ho = baseline["held_out"]
    tgt_ho = target_item["held_out"]
    if (
        base_ho is not None
        and tgt_ho is not None
        and base_ho["pass_rate"] is not None
        and tgt_ho["pass_rate"] is not None
        and base_ho["ci95"] is not None
        and tgt_ho["ci95"] is not None
    ):
        delta = round(tgt_ho["pass_rate"] - base_ho["pass_rate"], 4)
        headline = {
            "basis": "held_out",
            "baseline": baseline["run_ref"],
            "delta": delta,
            **called(
                held_out_differs,
                delta,
                baseline["held_out_graded"],
                target_item["held_out_graded"],
            ),
            "training": training,
        }
    else:
        # ``verdict`` stays "no_held_out" here for existing readers; the call on the
        # training change is ``training.verdict``.
        headline = {
            "basis": "training",
            "baseline": baseline["run_ref"],
            "delta": training_delta,
            "verdict": None if training_differs else "no_held_out",
            "verdict_reason": "reward_versions_differ"
            if training_differs
            else "no_held_out",
            "training": training,
        }

    stats_by_item = [_scenario_stats(c["points"]) for c in compared]
    if isinstance(target.roster, rl_sessions._CorpusRosterProtocol):
        train_scenarios = sorted(
            {
                k
                for st in stats_by_item
                for k in st
                if target.roster.get(k) == TaskSplit.TRAIN
            }
        )
    else:
        train_scenarios = sorted(
            {k for k, split in target.roster.items() if split == TaskSplit.TRAIN}
            | {k for st in stats_by_item for k in st}
        )
    titles = _scenario_title_map(target)
    counts = {"better": 0, "worse": 0, "same": 0, "too_few": 0}
    scenarios_out: list[dict[str, Any]] = []
    for scenario in train_scenarios:
        by_run = []
        for idx, c in enumerate(compared):
            scored, passed = stats_by_item[idx].get(scenario, (0, 0))
            by_run.append(
                {
                    "run_ref": c["run_ref"],
                    "pass_rate": round(passed / scored, 4) if scored > 0 else None,
                    "scored": scored,
                }
            )
        b_scored = by_run[0]["scored"]
        b_rate = by_run[0]["pass_rate"]
        t_scored = by_run[-1]["scored"]
        t_rate = by_run[-1]["pass_rate"]
        if training_differs:
            pass
        elif (
            b_scored < _MIN_SCORED_TO_CALL
            or t_scored < _MIN_SCORED_TO_CALL
            or b_rate is None
            or t_rate is None
        ):
            counts["too_few"] += 1
        else:
            call = _verdict(round(t_rate - b_rate, 4), b_scored, t_scored)
            counts[{"improved": "better", "worse": "worse"}.get(call, "same")] += 1
        scenarios_out.append(
            {
                "scenario": scenario,
                "title": titles.get(scenario, scenario),
                "by_run": by_run,
            }
        )

    return {
        "runs": [
            {
                "run_ref": c["run_ref"],
                "name": c["name"],
                "held_out": c["held_out"],
                "training_pass_rate": c["training_pass_rate"],
                "reward_versions": sorted(
                    training_versions[idx] | held_out_versions[idx]
                ),
            }
            for idx, c in enumerate(compared)
        ],
        "reward_versions_differ": differ(training_versions)
        or differ(held_out_versions),
        "headline": headline,
        "counts": counts,
        "scenarios": scenarios_out,
    }


__all__ = [
    "compare_runs",
    "get_held_out",
    "get_run",
    "held_out_view",
    "list_held_out",
    "list_locks",
    "list_runs",
    "list_workspace_runs",
    "resolve_ui_target",
    "start_held_out",
]

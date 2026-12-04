"""RL path B: only the model lives outside.

A trainer RL-trains the model behind its own agent. The agent runs in our sandbox exactly as in
a hosted run of the locked pair's train split; its model calls go to the trainer's endpoint
through a relay that labels each with its episode (ALK ``policy_relay``). The simulated customer
and the judge stay on our models, and each episode is graded as any run's is.

* **Train only, set here.** A run is always the lock's train split; a request cannot name a
  split, and a task outside the train roster is refused as the front door refuses it.
* **The key is a stored secret.** The trainer's key is kept encrypted as a
  ``HostedHarnessSecret``, never in the run's payload or a response, and reaches the sandbox
  only in ``secrets.json`` under the ``policy_endpoint`` purpose, which no customer process
  receives.
* **A reward is a graded verdict.** Passed is 1 and failed is 0; errored, skipped and ungraded
  are null, never 0. An episode whose agent made no call through the relay earned nothing the
  trainer's model did, so it is null with ``policy_not_called``.
* **Chat agents whose code we run.** Voice, phone, provider-hosted and HTTP-endpoint agents are
  refused up front: their model is not one the relay can stand in front of.
"""

from __future__ import annotations

import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

from django.conf import settings
from django.db.models import Prefetch

from agentcc.services.url_safety import ensure_public_http_url
from simulate.models import CallTranscript, HostedHarnessJob, HostedHarnessSecret
from simulate.models.harness_versioning import HarnessLockedVersion, TaskSplit
from simulate.services import rl_sessions
from simulate.services.harness_environment import environment_name
from simulate.services.harness_provider import request_organization, scope_jobs
from simulate.services.hosted_harness import HostedHarnessError

# The alias the trainer's key has in ``secrets.json``; ALK reads it by its purpose.
POLICY_SECRET_ALIAS = "FI_POLICY_API_KEY"
POLICY_SECRET_PURPOSE = "policy_endpoint"
# As agent-learning-kit ``fi/alk/harness/terminal_verdict.py`` defines them (the web backend does
# not ship that package): ``reward_for`` gives 1 to passed, 0 to failed and None to anything else,
# and every reward names the definition that scored it.
REWARD_DEFINITION = "futureagi.reward.v1"
REWARDS = {"passed": 1.0, "failed": 0.0}
POLICY_NOT_CALLED = "policy_not_called"
# A receipt scored under another definition than ours: its verdict is not our reward.
REWARD_DEFINITION_MISMATCH = "reward_definition_mismatch"
_POLICY_SECRET_PREFIX = "rl-policy:"
# Source kinds whose code we run in the sandbox. ``remote`` is an HTTP endpoint and ``provider``
# a provider-hosted agent, whose model we cannot reach.
_SOURCE_KINDS = frozenset({"github", "archive"})
# Connectors whose model runs at a provider or behind a voice transport.
_REFUSED_CONNECTORS = frozenset(
    {"vapi", "retell", "retell_chat", "phone", "livekit", "hosted_agent"}
)


def _refuse(code: str, message: str, status_code: int = 400) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code)


# --- POST /rl/runs ---------------------------------------------------------------------------


def _policy(policy: Mapping[str, str]) -> tuple[str, str]:
    """The trainer's endpoint as (base URL, key): public HTTPS only. Its shape is the
    request serializer's; this checks where it points."""
    base_url, api_key = policy["base_url"], policy["api_key"]
    try:
        target = urlsplit(base_url)
        scheme, hostname = target.scheme, target.hostname
    except ValueError:
        # ``https://[`` and the like: not a URL at all.
        scheme, hostname = "", None
    if scheme != "https" or not hostname:
        raise _refuse("policy_invalid", "policy.base_url must be an https:// URL.")
    from simulate.services.hosted_harness_gateway import _validate_egress_host

    try:
        # The checks the launch's egress makes, so a run is refused here, not in its sandbox.
        _validate_egress_host(hostname.lower())
        ensure_public_http_url(base_url, "policy.base_url", allow_unresolvable=True)
    except (HostedHarnessError, ValueError) as exc:
        raise _refuse(
            "policy_endpoint_private",
            "policy.base_url must be a public host: the sandbox reaches only public"
            " HTTPS endpoints, never a private network.",
        ) from exc
    return base_url.rstrip("/"), api_key


def _require_eligible(environment: HostedHarnessJob) -> None:
    """Refuse an agent whose model the relay cannot stand in front of."""
    from simulate.services.hosted_harness_gateway import _authored_modality

    payload = environment.payload or {}
    connector = str((payload.get("agent") or {}).get("connector") or "").lower()
    source = str((payload.get("source") or {}).get("kind") or "").lower()
    if source not in _SOURCE_KINDS or connector in _REFUSED_CONNECTORS:
        raise _refuse(
            "policy_agent_not_source",
            "Path B runs agents whose code runs in our sandbox; this environment's agent"
            " is hosted by a provider or reached at an endpoint, so its model calls cannot"
            " be sent to your trainer.",
            422,
        )
    if _authored_modality(environment) != "text":
        raise _refuse(
            "policy_agent_not_chat",
            "Path B runs chat agents only; this environment's agent is a voice agent.",
            422,
        )


def _authored_lock(request, env_name: str | None) -> HarnessLockedVersion:
    """The latest active lock of the caller's environment named ``env_name``. Path B runs the
    environment itself, from its source, so its lock needs no sealed release."""
    # shortcut: names are derived, so they are matched here, over the organization's active
    # locks; index a stored name if an organization ever holds thousands of locks.
    named = [
        lock
        for lock in rl_sessions.active_locks(request).select_related(
            "environment", "environment_version", "suite_version"
        )
        if env_name and environment_name(lock.environment) == env_name
    ]
    if not named:
        raise _refuse(
            "environment_not_found",
            f"No locked environment named {env_name!r}.",
            404,
        )
    if len({lock.environment_id for lock in named}) > 1:
        raise _refuse(
            "environment_ambiguous",
            f"More than one environment is named {env_name!r}; rename one so the name"
            " picks a single environment.",
            409,
        )
    return named[0]


def _forget_policy_key(organization_id: Any, name: str) -> None:
    """Delete a stored trainer key for good, as the sweep does: ``secret.delete()`` is a soft
    delete that keeps the encrypted value, and the sweep never sees a soft-deleted row. A
    queryset delete removes the row; ``all_objects`` would filter by the request's workspace,
    which a trainer key (no workspace) is not in."""
    HostedHarnessSecret.no_workspace_objects.filter(
        organization_id=organization_id, name=name
    ).delete()


def start_run(
    request, body: Mapping[str, Any], *, idempotency_key: str | None
) -> tuple[HostedHarnessJob, bool]:
    """Start a train-split run of the named environment whose agent calls the trainer's model.
    ``body`` is the request serializer's validated data.

    A repeated ``Idempotency-Key`` answers with the run it made, keeping that run's endpoint."""
    from simulate.services.harness_usage import require_harness_call_usage
    from simulate.services.hosted_harness import (
        VersionPicks,
        create_selected_harness_run,
        fail_unscheduled_run,
        requeue_unscheduled_run,
    )
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    rl_sessions.require_admissions_open()
    task_specs, trials = body.get("task_specs"), body["trials"]
    base_url, api_key = _policy(body["policy"])
    lock = _authored_lock(
        request, body.get("env_name") or request.headers.get("X-Deployment")
    )
    playable = rl_sessions.Playable.of(lock)
    for task in task_specs or ():
        rl_sessions.check_create({"task_spec": task}, playable)
    environment = lock.environment
    _require_eligible(environment)
    # The plan check the run-create view makes: a hosted run's calls are billable.
    require_harness_call_usage(environment)
    secret = HostedHarnessSecret.no_workspace_objects.create(
        organization=environment.organization,
        name=f"{_POLICY_SECRET_PREFIX}{uuid.uuid4()}",
        encrypted_value=api_key,
    )
    endpoint = {"base_url": base_url, "secret": secret.name}
    try:
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=list(task_specs or []),
            split=TaskSplit.TRAIN,
            trials=trials,
            idempotency_key=f"rl-run:{idempotency_key or uuid.uuid4()}",
            picks=VersionPicks(
                environment_version_id=lock.environment_version_id,
                suite_version_id=lock.suite_version_id,
            ),
            extra_metadata={"policy_endpoint": endpoint},
        )
    except Exception:
        _forget_policy_key(environment.organization_id, secret.name)
        raise
    if not created:
        earlier = ((run.payload or {}).get("metadata") or {}).get(
            "policy_endpoint"
        ) or {}
        # A repeat of a run the scheduler never took runs it now, with this request's key:
        # the failed start already deleted the key it was made with.
        requeued = requeue_unscheduled_run(run, metadata={"policy_endpoint": endpoint})
        if requeued is None:
            # The repeat keeps the endpoint its run was made with.
            _forget_policy_key(environment.organization_id, secret.name)
            return run, False
        run = requeued
        if earlier.get("secret"):
            _forget_policy_key(environment.organization_id, earlier["secret"])
    try:
        retry = run.payload["retry"]
        start_hosted_harness_gateway_workflow(
            str(run.id),
            (
                getattr(settings, "HARNESS_PUBLIC_BASE_URL", "")
                or request.build_absolute_uri("/")
            ).rstrip("/"),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except Exception as exc:
        # A run still queued never launches, so nothing reads its key again.
        if fail_unscheduled_run(run):
            _forget_policy_key(environment.organization_id, secret.name)
        raise _refuse(
            "scheduler_unavailable",
            "The run could not be scheduled; start it again.",
            503,
        ) from exc
    # A requeued repeat answers as a repeat: the run is the one the first request made.
    return run, created


def run_view(run: HostedHarnessJob) -> dict[str, Any]:
    metadata = run.payload.get("metadata") or {}
    return {
        "run_id": str(run.id),
        "env_name": environment_name(run.locked_version.environment),
        "split": run.split,
        "task_specs": list(metadata.get("selected_scenario_keys") or []),
        "trials": int(metadata.get("trials") or 1),
        "episodes": len(metadata.get("execution_manifest") or []),
        "policy": {"base_url": metadata["policy_endpoint"]["base_url"]},
        "state": run.state,
    }


# --- what the sandbox gets -------------------------------------------------------------------


def policy_launch(job: HostedHarnessJob) -> tuple[str, str] | None:
    """A path-B run's (base URL, key) for its sandbox; None for every other run."""
    endpoint = (job.payload.get("metadata") or {}).get("policy_endpoint")
    if not endpoint:
        return None
    secret = HostedHarnessSecret.no_workspace_objects.filter(
        organization_id=job.organization_id, name=endpoint["secret"]
    ).first()
    if secret is None:
        raise _refuse(
            "policy_endpoint_unavailable",
            "the trainer endpoint's key is no longer stored",
            422,
        )
    return endpoint["base_url"], secret.get_value()


def forget_ended_policy_keys() -> int:
    """Delete the stored trainer keys of path-B runs that have ended, as a terminal run
    never launches again. Returns how many were deleted."""
    from simulate.services.hosted_harness import _TERMINAL_STATES

    stored = HostedHarnessSecret.no_workspace_objects.filter(
        name__startswith=_POLICY_SECRET_PREFIX
    )
    ended = HostedHarnessJob.no_workspace_objects.filter(
        state__in=_TERMINAL_STATES,
        payload__metadata__policy_endpoint__secret__in=list(
            stored.values_list("name", flat=True)
        ),
    ).values_list("payload__metadata__policy_endpoint__secret", flat=True)
    deleted, _ = stored.filter(name__in=list(ended)).delete()
    return deleted


# --- GET /rl/runs/<id>/episodes --------------------------------------------------------------


def run_of(request, run_id: str) -> HostedHarnessJob:
    """The caller's path-B run; any other run, or another organization's, is a 404."""
    try:
        key = uuid.UUID(str(run_id))
    except ValueError:
        key = None
    run = (
        scope_jobs(
            HostedHarnessJob.no_workspace_objects.filter(
                id=key,
                organization=request_organization(request),
                split=TaskSplit.TRAIN,
                payload__metadata__has_key="policy_endpoint",
            ),
            request,
        )
        .select_related(
            "locked_version__environment",
            "locked_version__environment_version",
            "locked_version__suite_version",
        )
        .first()
        if key
        else None
    )
    if run is None:
        raise _refuse("run_not_found", f"unknown run {run_id}", 404)
    return run


def reward(
    status: str, policy_calls: int | None, reward_definition: str | None = None
) -> tuple[float | None, str | None]:
    """The trainer's reward for one receipt, and the code that says why it is null when it is.

    ``policy_calls`` missing on a graded receipt means no relay counted for it: as untrained as
    zero. A receipt naming another ``reward_definition`` than ours was scored by rules this
    mapping does not know, so it earns none; one naming none predates the stamp."""
    if reward_definition not in (None, REWARD_DEFINITION):
        return None, REWARD_DEFINITION_MISMATCH
    if status in REWARDS and not policy_calls:
        return None, POLICY_NOT_CALLED
    if status == "skipped":
        return None, "skipped"
    return REWARDS.get(status), None


def _provenance(run: HostedHarnessJob, task: str) -> dict[str, Any]:
    """What was scored: the locked environment and suite versions, by content hash."""
    lock = run.locked_version
    return {
        "environment": {
            "name": environment_name(lock.environment),
            "digest": lock.environment_version.hash,
        },
        "suite": {"name": lock.label, "digest": lock.suite_version.hash},
        "task": task,
        "split": run.split,
    }


def _observations(body: Mapping[str, Any]) -> dict[str, Any]:
    """Each task sub-goal's outcome, as ALK's path A returns it: beside the reward, never in it."""
    return {
        "sub_goals": {
            goal["name"]: goal.get("held")
            for goal in body.get("sub_goals") or []
            if goal.get("name") and goal.get("subject") in (None, "task")
        }
    }


def _episode(run: HostedHarnessJob, execution) -> dict[str, Any]:
    task = execution.source_scenario.scenario_key
    receipt = getattr(execution, "receipt", None)
    episode: dict[str, Any] = {
        "episode_id": str(execution.call_execution_id),
        "task_spec": task,
        "trial_index": execution.trial_index,
        "finished": receipt is not None,
        "reward": None,
        "grading": None,
        "transcript": None,
        "policy_calls": None,
    }
    if receipt is None:
        return episode
    body = receipt.body or {}
    call = body.get("call") or {}
    failure = body.get("failure") or {}
    from simulate.services.hosted_harness import (
        _TERMINAL_STATES,
        PLATFORM_FAILURE_DOMAINS,
    )

    if (
        run.state not in _TERMINAL_STATES
        and failure.get("domain") in PLATFORM_FAILURE_DOMAINS
    ):
        # The platform lost this attempt and the run will play it again: no result yet.
        episode["finished"] = False
        return episode
    policy_calls = call.get("policy_calls")
    value, code = reward(receipt.status, policy_calls, call.get("reward_definition"))
    episode.update(
        reward=value,
        policy_calls=policy_calls,
        grading={
            "graded": value is not None,
            "status": receipt.status,
            "code": code or failure.get("code"),
            "detail": failure.get("message") or body.get("reason"),
            "reward_definition": REWARD_DEFINITION,
            "provenance": _provenance(run, task),
            # An episode with no label has no sub-goal outcomes to shape from either.
            "observations": _observations(body if value is not None else {}),
        },
        transcript=[
            {"role": line.speaker_role, "content": line.content}
            for line in execution.call_execution.transcripts.all()
        ],
    )
    return episode


def episodes(run: HostedHarnessJob) -> list[dict[str, Any]]:
    executions = (
        run.scenario_executions.select_related(
            "source_scenario", "receipt", "call_execution"
        )
        .prefetch_related(
            Prefetch(
                "call_execution__transcripts",
                queryset=CallTranscript.objects.order_by("start_time_ms", "id").only(
                    "call_execution_id", "speaker_role", "content"
                ),
            )
        )
        .order_by("source_scenario__scenario_key", "trial_index")
    )
    return [_episode(run, execution) for execution in executions]


__all__ = [
    "POLICY_NOT_CALLED",
    "POLICY_SECRET_ALIAS",
    "POLICY_SECRET_PURPOSE",
    "REWARD_DEFINITION",
    "REWARD_DEFINITION_MISMATCH",
    "episodes",
    "forget_ended_policy_keys",
    "policy_launch",
    "reward",
    "run_of",
    "run_view",
    "start_run",
]

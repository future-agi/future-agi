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

from agentcc.services.url_safety import ensure_public_http_url
from simulate.models import HostedHarnessJob, HostedHarnessSecret
from simulate.models.harness_versioning import TaskSplit
from simulate.services import rl_sessions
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

_REQUEST_FIELDS = frozenset({"env_name", "task_specs", "trials", "policy"})
_POLICY_FIELDS = frozenset({"base_url", "api_key"})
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


def _policy(value: object) -> tuple[str, str]:
    """The trainer's endpoint as (base URL, key): public HTTPS only."""
    if not isinstance(value, Mapping) or set(value) - _POLICY_FIELDS:
        raise _refuse(
            "policy_invalid", "policy is {base_url, api_key} and nothing else."
        )
    base_url, api_key = value.get("base_url"), value.get("api_key")
    if not isinstance(api_key, str) or not api_key.strip():
        raise _refuse("policy_invalid", "policy.api_key is required.")
    target = urlsplit(base_url) if isinstance(base_url, str) else None
    if target is None or target.scheme != "https" or not target.hostname:
        raise _refuse("policy_invalid", "policy.base_url must be an https:// URL.")
    from simulate.services.hosted_harness_gateway import _validate_egress_host

    try:
        # The checks the launch's egress makes, so a run is refused here, not in its sandbox.
        _validate_egress_host(target.hostname.lower())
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


def _request(body: Mapping[str, Any]) -> tuple[list[str] | None, int, tuple[str, str]]:
    unknown = sorted(set(body) - _REQUEST_FIELDS)
    if unknown:
        # ``split`` among them: a run is always the train split, so it is not a field.
        raise _refuse(
            "unknown_field", f"Unknown field(s): {', '.join(unknown)}.", status_code=400
        )
    task_specs = body.get("task_specs")
    if task_specs is not None and (
        not isinstance(task_specs, list)
        or not all(isinstance(one, str) and one for one in task_specs)
    ):
        raise _refuse("task_specs_invalid", "task_specs is a list of task handles.")
    trials = body.get("trials", 1)
    if not isinstance(trials, int) or isinstance(trials, bool):
        raise _refuse("trials_invalid", "trials is a whole number.")
    return task_specs, trials, _policy(body.get("policy"))


def start_run(
    request, body: Mapping[str, Any], *, idempotency_key: str | None
) -> tuple[HostedHarnessJob, bool]:
    """Start a train-split run of the named environment whose agent calls the trainer's model.

    A repeated ``Idempotency-Key`` answers with the run it made, keeping that run's endpoint."""
    from simulate.services.hosted_harness import (
        VersionPicks,
        create_selected_harness_run,
        fail_unscheduled_run,
    )
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    task_specs, trials, (base_url, api_key) = _request(body)
    playable = rl_sessions.resolve_playable(
        request, body.get("env_name") or request.headers.get("X-Deployment")
    )
    for task in task_specs or ():
        rl_sessions.check_create({"task_spec": task}, playable)
    lock = playable.lock
    environment = lock.environment
    _require_eligible(environment)
    secret = HostedHarnessSecret.no_workspace_objects.create(
        organization=environment.organization,
        name=f"rl-policy:{uuid.uuid4()}",
        encrypted_value=api_key,
    )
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
            extra_metadata={
                "policy_endpoint": {"base_url": base_url, "secret": secret.name}
            },
        )
    except Exception:
        secret.delete()
        raise
    if not created:
        # The repeat keeps the endpoint its run was made with.
        secret.delete()
        return run, False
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
        fail_unscheduled_run(run)
        raise _refuse(
            "scheduler_unavailable",
            "The run could not be scheduled; start it again.",
            503,
        ) from exc
    return run, True


def run_view(run: HostedHarnessJob) -> dict[str, Any]:
    metadata = run.payload.get("metadata") or {}
    return {
        "run_id": str(run.id),
        "env_name": run.locked_version.environment_release.name,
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
            "locked_version__environment_release", "locked_version__suite_release"
        )
        .first()
        if key
        else None
    )
    if run is None:
        raise _refuse("run_not_found", f"unknown run {run_id}", 404)
    return run


def reward(status: str, policy_calls: int | None) -> tuple[float | None, str | None]:
    """The trainer's reward for one receipt, and the code that says why it is null when it is.

    ``policy_calls`` missing on a graded receipt means no relay counted for it: as untrained as
    zero."""
    if status in REWARDS and not policy_calls:
        return None, POLICY_NOT_CALLED
    if status == "skipped":
        return None, "skipped"
    return REWARDS.get(status), None


def _provenance(run: HostedHarnessJob, task: str) -> dict[str, Any]:
    lock = run.locked_version
    return {
        "environment": {
            "name": lock.environment_release.name,
            "digest": lock.environment_release.digest,
        },
        "suite": {"name": lock.suite_release.name, "digest": lock.suite_release.digest},
        "task": task,
        "split": run.split,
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
    policy_calls = call.get("policy_calls")
    value, code = reward(receipt.status, policy_calls)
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
        },
        transcript=[
            {"role": role, "content": content}
            for role, content in execution.call_execution.transcripts.order_by(
                "start_time_ms", "id"
            ).values_list("speaker_role", "content")
        ],
    )
    return episode


def episodes(run: HostedHarnessJob) -> list[dict[str, Any]]:
    executions = (
        run.scenario_executions.select_related("source_scenario", "receipt")
        .order_by("source_scenario__scenario_key", "trial_index")
        .all()
    )
    return [_episode(run, execution) for execution in executions]


__all__ = [
    "POLICY_NOT_CALLED",
    "POLICY_SECRET_ALIAS",
    "POLICY_SECRET_PURPOSE",
    "REWARD_DEFINITION",
    "episodes",
    "policy_launch",
    "reward",
    "run_of",
    "run_view",
    "start_run",
]

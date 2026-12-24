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

import json
import uuid
from collections.abc import Mapping
from typing import Any
from urllib.parse import urlsplit

import structlog
from django.conf import settings
from django.db.models import F, Prefetch, Window
from django.db.models.functions import RowNumber

from agentcc.services.url_safety import ensure_public_http_url
from simulate.models import (
    CallTranscript,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessSecret,
)
from simulate.models.chat_message import ChatMessageModel
from simulate.models.harness_versioning import HarnessLockedVersion, TaskSplit
from simulate.services import rl_harness, rl_sessions
from simulate.services.harness_environment import environment_name
from simulate.services.harness_versioning.locked_versions import locked_version_splits
from simulate.services.hosted_harness import TERMINAL_JOB_STATES, HostedHarnessError
from simulate.services.hosted_harness_gateway import contract_modality
from simulate.services.hosted_harness_ingress import public_base_url
from simulate.services.rl_reward_definitions import (
    KNOWN_REWARD_DEFINITIONS as KNOWN_REWARD_DEFINITIONS,
)
from simulate.services.rl_reward_definitions import (
    KNOWN_WEIGHTED_REWARDS as KNOWN_WEIGHTED_REWARDS,
)
from simulate.services.rl_reward_definitions import (
    REWARD_DEFINITION as REWARD_DEFINITION,
)
from simulate.services.rl_reward_definitions import (
    WEIGHTED_REWARD_V1 as WEIGHTED_REWARD_V1,
)

logger = structlog.get_logger(__name__)

# The alias the trainer's key has in ``secrets.json``; ALK reads it by its purpose.
POLICY_SECRET_ALIAS = "FI_POLICY_API_KEY"
POLICY_SECRET_PURPOSE = "policy_endpoint"
REWARDS = {"passed": 1.0, "failed": 0.0}
POLICY_NOT_CALLED = "policy_not_called"
POLICY_NOT_ROUTED = "policy_not_routed"
POLICY_NOT_ROUTED_MESSAGE = (
    "The agent answered without calling the trainer's policy endpoint (0 policy calls "
    "recorded). Ensure your agent reads OPENAI_BASE_URL (and OPENAI_API_KEY) rather than "
    "hardcoding a provider URL or client."
)
TRAINER_POLICY_UNREACHABLE = "trainer_policy_unreachable"
TRAINER_POLICY_UNREACHABLE_MESSAGE = (
    "The agent routed model calls to the trainer's policy endpoint, but every attempted "
    "request failed before returning a response. Check that your trainer policy endpoint "
    "is reachable and healthy."
)
# A receipt scored under another definition than ours: its verdict is not our reward.
REWARD_DEFINITION_MISMATCH = "reward_definition_mismatch"
# A harness run whose receipt did not record a CLI harness execution (e.g. older ALK ran own agent).
HARNESS_NOT_RUN = "harness_not_run"
_POLICY_SECRET_PREFIX = "rl-policy:"
# Source kinds whose code we run in the sandbox. ``remote`` is an HTTP endpoint and ``provider``
# a provider-hosted agent, whose model we cannot reach.
_SOURCE_KINDS = frozenset({"github", "archive"})
# A build writes ``chat`` for a text agent; either is an agent a trainer's model can answer for.
_CHAT_MODALITIES = frozenset({"chat", "text"})
# Connectors whose model runs at a provider or behind a voice transport.
_REFUSED_CONNECTORS = frozenset(
    {"vapi", "retell", "retell_chat", "phone", "livekit", "hosted_agent"}
)


def _refuse(code: str, message: str, status_code: int = 400) -> HostedHarnessError:
    return HostedHarnessError(code, message, status_code=status_code)


# --- POST /rl/runs ---------------------------------------------------------------------------


def _policy(policy: Mapping[str, str]) -> tuple[str, str, str, str | None]:
    """The trainer's endpoint as (base URL, key, url_mode, model): public HTTPS only. Its
    shape is the request serializer's; this checks where it points."""
    base_url, api_key = policy["base_url"], policy["api_key"]
    url_mode = policy.get("url_mode", "header")
    raw_model = policy.get("model")
    model = str(raw_model).strip() or None if raw_model is not None else None
    if url_mode not in ("header", "path"):
        raise _refuse("policy_invalid", "policy.url_mode must be 'header' or 'path'.")
    try:
        target = urlsplit(base_url)
        scheme, hostname = target.scheme, target.hostname
    except ValueError:
        # ``https://[`` and the like: not a URL at all.
        scheme, hostname = "", None
    if scheme != "https" or not hostname:
        raise _refuse("policy_invalid", "policy.base_url must be an https:// URL.")
    if target.username is not None or target.password is not None or target.query:
        raise _refuse(
            "policy_invalid",
            "policy.base_url must not include credentials or query parameters.",
        )
    from simulate.services.hosted_harness_gateway import _validate_egress_host

    try:
        # The checks the launch's egress makes, so a run is refused here, not in its sandbox.
        _validate_egress_host(hostname.lower())
        ensure_public_http_url(base_url, "policy.base_url", allow_unresolvable=True)
    except (HostedHarnessError, ValueError) as exc:
        raise _refuse(
            "policy_endpoint_private",
            "policy.base_url must be a public host: your environment reaches only public"
            " HTTPS endpoints, never a private network.",
        ) from exc
    return base_url.rstrip("/"), api_key, url_mode, model


def _require_eligible(environment: HostedHarnessJob) -> None:
    """Refuse an agent whose model the relay cannot stand in front of."""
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
    modality = contract_modality(environment)
    if modality in _CHAT_MODALITIES:
        return
    if modality == "voice":
        raise _refuse(
            "policy_agent_not_chat",
            "Path B runs chat agents only; this environment's agent is a voice agent"
            " (authored modality 'voice').",
            422,
        )
    raise _refuse(
        "policy_agent_modality_unknown",
        "Path B runs chat agents only; this environment's authored modality is "
        + (f"{modality!r}" if modality else "not recorded yet")
        + ", so it cannot be run as one.",
        422,
    )


def _require_harness_eligible(environment: HostedHarnessJob) -> None:
    """Refuse a CLI-harness Path B run when the flag is off, egress enforcement is disabled,
    or the environment is not an eligible coding benchmark (container_shell, repo_patch_swe,
    or harbor_bundle; never CTF)."""
    if not getattr(settings, "RL_CLI_HARNESS", False):
        raise _refuse(
            "cli_harness_unavailable",
            "Multi-harness Path B runs are not enabled for this deployment.",
            422,
        )
    if bool(getattr(settings, "ALK_HOSTED_EGRESS_UNRESTRICTED", False)):
        raise _refuse(
            "cli_harness_unrestricted_egress_refused",
            "CLI harness runs require sandbox egress enforcement; disable "
            "ALK_HOSTED_EGRESS_UNRESTRICTED.",
            400,
        )
    from simulate.services.public_benchmarks import benchmark_release_metadata

    meta = benchmark_release_metadata(environment)
    if meta is None:
        raise _refuse(
            "harness_environment_ineligible",
            "CLI harness runs require a locked coding benchmark environment "
            "(container_shell, repo_patch_swe, or harbor_bundle).",
            422,
        )
    benchmark_id = str(meta.get("benchmark_id") or "").strip().lower()
    category = str(meta.get("category") or "").strip().lower()
    runner_kind = str(meta.get("runner_kind") or "").strip().lower()
    world_runtime = str(meta.get("world_runtime") or "").strip().lower()
    if (
        benchmark_id in rl_harness.EXCLUDED_BENCHMARK_IDS
        or "ctf" in benchmark_id
        or category == "ctf"
        or "ctf" in world_runtime
    ):
        raise _refuse(
            "harness_ctf_unsupported",
            "CLI harness runs do not support CTF benchmarks.",
            422,
        )
    if runner_kind not in rl_harness.ELIGIBLE_RUNNER_KINDS:
        raise _refuse(
            "harness_environment_ineligible",
            f"CLI harness runs support container_shell, repo_patch_swe, and harbor_bundle "
            f"benchmarks; this environment uses {runner_kind or 'unknown'!r}.",
            422,
        )


def _lock_matches_digest(lock: HarnessLockedVersion, release_digest: str) -> bool:
    env_digest = lock.environment_version.hash
    suite_digest = lock.suite_version.hash
    return release_digest in (
        env_digest,
        suite_digest,
        f"{env_digest}:{suite_digest}",
    )


def _authored_lock(
    request,
    env_name: str | None,
    *,
    lock_id: str | None = None,
    release_digest: str | None = None,
    from_headers: bool = True,
) -> HarnessLockedVersion:
    """The matching active lock of the caller's environment named ``env_name`` (newest when no
    pin is sent). Path B runs the environment itself, from its source, so its lock needs no
    sealed release."""
    not_found = _refuse(
        "environment_not_found",
        f"No locked environment named {env_name!r}.",
        404,
    )
    if not env_name:
        raise not_found
    # shortcut: names are derived, so they are matched here, over the organization's active
    # locks; index a stored name if an organization ever holds thousands of locks.
    named: list[HarnessLockedVersion] = [
        lock
        for lock in rl_sessions.active_locks(request).select_related(
            "environment", "environment_version", "suite_version"
        )
        if environment_name(lock.environment) == env_name
    ]
    if not named:
        if rl_sessions.is_ready_name(request, env_name):
            # A run plays the environment's own agent from its source, which a ready
            # environment from the catalogue does not give us.
            raise _refuse(
                "environment_not_runnable",
                f"{env_name!r} is a ready environment. Training sessions and policy_only"
                " evaluations can use it, but a run or a hosted_agent evaluation plays your"
                " environment's own agent, so it needs an environment you locked: use one of"
                " your organization's locked environments.",
                422,
            )
        raise not_found
    if len({lock.environment_id for lock in named}) > 1:
        raise rl_sessions.environment_ambiguous(env_name)
    if from_headers:
        header_lock_id, header_digest = rl_sessions.pin_from_request(request)
        lock_id = _resolve_pin_value(header_lock_id, lock_id, "lock_id")
        release_digest = _resolve_pin_value(
            header_digest, release_digest, "release_digest"
        )
    if lock_id is not None:
        normalized_lock_id = rl_sessions.normalize_lock_id(lock_id)
        match = next(
            (lock for lock in named if str(lock.id).lower() == normalized_lock_id),
            None,
        )
        if match is None:
            raise _refuse(
                "lock_mismatch",
                f"Environment {env_name!r} is not on locked version {lock_id!r}.",
                409,
            )
        if release_digest is not None and not _lock_matches_digest(
            match, release_digest
        ):
            raise _refuse(
                "lock_mismatch",
                f"Lock {match.id} is not on release digest {release_digest!r}.",
                409,
            )
        return match
    if release_digest is not None:
        matches = [lock for lock in named if _lock_matches_digest(lock, release_digest)]
        if not matches:
            raise _refuse(
                "lock_mismatch",
                f"Environment {env_name!r} is not on release digest {release_digest!r}.",
                409,
            )
        if len(matches) > 1:
            raise _refuse(
                "lock_mismatch",
                f"Environment {env_name!r} has multiple active locks for release digest"
                f" {release_digest!r}; pass"
                " '<env_digest>:<suite_digest>' or 'lock_id' to select one.",
                409,
            )
        return matches[0]
    return named[0]


def _key_id(request) -> str | None:
    key = getattr(request, "org_api_key", None)
    return str(key.id) if key is not None else None


def _forget_policy_key(organization_id: Any, name: str) -> None:
    """Delete a stored trainer key for good, as the sweep does: ``secret.delete()`` is a soft
    delete that keeps the encrypted value, and the sweep never sees a soft-deleted row. A
    queryset delete removes the row; ``all_objects`` would filter by the request's workspace,
    which a trainer key (no workspace) is not in."""
    HostedHarnessSecret.no_workspace_objects.filter(
        organization_id=organization_id, name=name
    ).delete()


def _resolve_pin_value(
    header_value: str | None, body_value: str | None, field_name: str
) -> str | None:
    """Return the single pin value from header or body, or refuse on conflict."""
    if header_value and body_value and header_value != body_value:
        raise _refuse(
            "lock_mismatch",
            f"Conflicting {field_name} values between header and request body.",
            409,
        )
    return header_value or body_value


def start_run(
    request, body: Mapping[str, Any], *, idempotency_key: str | None
) -> tuple[HostedHarnessJob, bool]:
    """Start a train-split run of the named environment whose agent calls the trainer's model.
    ``body`` is the request serializer's validated data.

    A repeated ``Idempotency-Key`` answers with the run it made, keeping that run's endpoint."""
    from simulate.models import RlTrainingRun
    from simulate.services.hosted_harness import (
        VersionPicks,
        create_selected_harness_run,
        fail_unscheduled_run,
        requeue_unscheduled_run,
    )
    from simulate.services.rl_training_runs import (
        join_or_create_training_run,
        parse_attempt_labels,
    )
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    rl_sessions.require_admissions_open()
    training_run_name, round_value, checkpoint = parse_attempt_labels(
        training_run=body.get("training_run"),
        round_value=body.get("round"),
        checkpoint=body.get("checkpoint"),
        training_run_present="training_run" in body
        and body.get("training_run") is not None,
        round_present="round" in body and body.get("round") is not None,
        checkpoint_present="checkpoint" in body and body.get("checkpoint") is not None,
    )
    task_specs, trials = body.get("task_specs"), body["trials"]
    base_url, api_key, url_mode, model = _policy(body["policy"])
    raw_lock_id = body.get("lock_id")
    body_lock_id = rl_sessions.normalize_lock_id(
        str(raw_lock_id) if raw_lock_id is not None else None
    )
    body_digest = (body.get("release_digest") or "").strip() or None
    lock = _authored_lock(
        request,
        body.get("env_name") or request.headers.get("X-Deployment"),
        lock_id=body_lock_id,
        release_digest=body_digest,
    )
    roster = locked_version_splits(lock.id).splits
    for task in task_specs or ():
        rl_sessions.require_train_task(roster, task)
    environment = lock.environment
    harness = body.get("harness")
    if harness is not None:
        _require_harness_eligible(environment)
    else:
        _require_eligible(environment)
    # Its calls bill as a simulation's do (the run's usage reports); out of credits, it never starts.
    rl_sessions.require_rl_usage(lock, environment.organization_id)
    platform_base_url = public_base_url(request, error_status=503)
    training_run = None
    if training_run_name is not None:
        training_run = join_or_create_training_run(
            organization=environment.organization,
            workspace=environment.workspace,
            environment=environment,
            name=training_run_name,
            trains=RlTrainingRun.Trains.AGENT,
            api_key=getattr(request, "org_api_key", None),
            round_value=round_value,
            checkpoint=checkpoint,
        )
    task_count = (
        len(task_specs)
        if task_specs
        else sum(1 for split_name in roster.values() if split_name == TaskSplit.TRAIN)
    )
    org_session_cap = int(
        getattr(
            settings,
            "RL_MAX_LIVE_SANDBOXES",
            rl_sessions.MAX_LIVE_SANDBOXES_PER_ORGANIZATION,
        )
    )
    max_slots = int(getattr(settings, "HARNESS_MAX_WORLD_SLOTS", 8))
    requested_parallelism = body.get("parallelism")
    episode_count = max(task_count * trials, 1)
    parallelism = max(
        1,
        min(
            requested_parallelism
            if requested_parallelism is not None
            else episode_count,
            max_slots,
            org_session_cap,
            episode_count,
        ),
    )
    secret = HostedHarnessSecret.no_workspace_objects.create(
        organization=environment.organization,
        name=f"{_POLICY_SECRET_PREFIX}{uuid.uuid4()}",
        encrypted_value=api_key,
    )
    endpoint: dict[str, Any] = {
        "base_url": base_url,
        "secret": secret.name,
    }
    if url_mode and url_mode != "header":
        endpoint["url_mode"] = url_mode
    if model is not None:
        endpoint["model"] = model
    extra_metadata: dict[str, Any] = {
        "policy_endpoint": endpoint,
        # The key that started it: disabling or deleting it stops the run.
        "rl_api_key_id": _key_id(request),
    }
    if harness is not None:
        selected_tasks = (
            list(task_specs)
            if task_specs
            else sorted(
                key
                for key, split_name in roster.items()
                if split_name == TaskSplit.TRAIN
            )
        )
        harness_assignments = rl_harness.assignments(
            selected_tasks, roster, harness["names"], trials
        )
        extra_metadata["cli_harness"] = rl_harness.build_cli_harness_metadata(
            harness, harness_assignments
        )
    if training_run is not None:
        extra_metadata["training_run_id"] = str(training_run.id)
        extra_metadata["training_run"] = training_run.name
    if round_value is not None:
        extra_metadata["round"] = round_value
    if checkpoint:
        extra_metadata["checkpoint"] = checkpoint
    try:
        run, created = create_selected_harness_run(
            environment,
            scenario_keys=list(task_specs or []),
            split=TaskSplit.TRAIN,
            trials=trials,
            parallelism=parallelism,
            max_trials=20,
            idempotency_key=f"rl-run:{idempotency_key or uuid.uuid4()}",
            picks=VersionPicks(
                agent_version_id=lock.agent_version_id,
                environment_version_id=lock.environment_version_id,
                suite_version_id=lock.suite_version_id,
            ),
            extra_metadata=extra_metadata,
            max_credits=body.get("max_credits"),
            apply_policy=True,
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
            platform_base_url,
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


def _locked(run: HostedHarnessJob) -> HarnessLockedVersion:
    """A trainer run's locked version; every one is made with one, so a run without is refused."""
    lock = run.locked_version
    if lock is None:
        raise _refuse("run_not_found", f"run {run.id} has no locked version", 404)
    return lock


def run_view(run: HostedHarnessJob) -> dict[str, Any]:
    metadata = run.payload.get("metadata") or {}
    runtime = run.payload.get("runtime") or {}
    lock = _locked(run)
    cancel_reason = run.cancel_reason or None
    if cancel_reason == POLICY_NOT_ROUTED:
        error: dict[str, str] | None = {
            "code": POLICY_NOT_ROUTED,
            "message": POLICY_NOT_ROUTED_MESSAGE,
        }
    elif cancel_reason == TRAINER_POLICY_UNREACHABLE:
        error = {
            "code": TRAINER_POLICY_UNREACHABLE,
            "message": TRAINER_POLICY_UNREACHABLE_MESSAGE,
        }
    else:
        error = None
    policy_meta = metadata["policy_endpoint"]
    declared_model = (
        policy_meta.get("model")
        or ((run.payload.get("agent") or {}).get("config") or {}).get("model")
        or None
    )
    policy_view: dict[str, Any] = {"base_url": policy_meta["base_url"]}
    if declared_model is not None:
        policy_view["model"] = declared_model
    return {
        "run_id": str(run.id),
        "env_name": environment_name(lock.environment),
        "split": run.split,
        "task_specs": list(metadata.get("selected_scenario_keys") or []),
        "trials": int(metadata.get("trials") or 1),
        "parallelism": int(runtime.get("parallelism") or 1),
        "episodes": len(metadata.get("execution_manifest") or [])
        or int(run.scenario_count or 0),
        "policy": policy_view,
        "state": run.state,
        "training_run": metadata.get("training_run"),
        "round": metadata.get("round"),
        "checkpoint": metadata.get("checkpoint"),
        "cancel_reason": cancel_reason,
        "error": error,
    }


# --- what the sandbox gets -------------------------------------------------------------------


def policy_launch(job: HostedHarnessJob) -> tuple[str, str, str] | None:
    """A path-B run's (base URL, key, url_mode) for its sandbox; None for every other run."""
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
    return endpoint["base_url"], secret.get_value(), endpoint.get("url_mode", "header")


def policy_model(job: HostedHarnessJob) -> str | None:
    """The optional policy.model override for a path-B run, or None."""
    endpoint = (job.payload.get("metadata") or {}).get("policy_endpoint")
    if not endpoint:
        return None
    model = endpoint.get("model")
    return str(model).strip() or None if model else None


_ACTIVE_JOB_STATES = tuple(
    state.value
    for state in HostedHarnessJob.State
    if state.value not in TERMINAL_JOB_STATES
)


def forget_ended_policy_keys() -> int:
    """Delete the stored trainer keys of path-B runs and test evaluations that have ended, as a
    terminal run never launches again. Returns how many were deleted."""
    from simulate.models import RlEvaluation

    stored = HostedHarnessSecret.no_workspace_objects.filter(
        name__startswith=_POLICY_SECRET_PREFIX
    )
    stored_names = list(stored.values_list("name", flat=True))
    if not stored_names:
        return 0
    # Scope to the small active-state set (indexed by idx_hjob_state_deadline)
    # rather than scanning all historical terminal HostedHarnessJob JSONB rows.
    live_eval_secrets = set(
        RlEvaluation.no_workspace_objects.filter(
            state__in=(RlEvaluation.State.PENDING, RlEvaluation.State.RUNNING),
            policy_secret__in=stored_names,
        ).values_list("policy_secret", flat=True)
    )
    live_job_secrets = set(
        HostedHarnessJob.no_workspace_objects.filter(
            state__in=_ACTIVE_JOB_STATES,
            split=TaskSplit.TRAIN,
            payload__metadata__policy_endpoint__secret__in=stored_names,
        ).values_list("payload__metadata__policy_endpoint__secret", flat=True)
    )
    in_use = live_eval_secrets | live_job_secrets
    candidates = [name for name in stored_names if name not in in_use]
    if not candidates:
        return 0
    # Confirm each candidate belongs to an ended evaluation or terminal job
    # (scoped by the secret's organization so idx_hjob_org_state narrows it).
    ended_evals = list(
        RlEvaluation.no_workspace_objects.filter(
            state__in=(
                RlEvaluation.State.COMPLETED,
                RlEvaluation.State.FAILED,
                RlEvaluation.State.CANCELED,
            ),
            policy_secret__in=candidates,
        ).values_list("policy_secret", flat=True)
    )
    remaining = [name for name in candidates if name not in set(ended_evals)]
    ended_jobs: list[str] = []
    if remaining:
        org_ids = list(
            stored.filter(name__in=remaining)
            .values_list("organization_id", flat=True)
            .distinct()
        )
        ended_jobs = list(
            HostedHarnessJob.no_workspace_objects.filter(
                organization_id__in=org_ids,
                state__in=TERMINAL_JOB_STATES,
                split=TaskSplit.TRAIN,
                payload__metadata__policy_endpoint__secret__in=remaining,
            ).values_list("payload__metadata__policy_endpoint__secret", flat=True)
        )
    to_delete = list(set(ended_jobs) | set(ended_evals))
    if not to_delete:
        return 0
    deleted, _ = stored.filter(name__in=to_delete).delete()
    if ended_evals:
        RlEvaluation.no_workspace_objects.filter(policy_secret__in=ended_evals).update(
            policy_secret=""
        )
    return deleted


# --- GET /rl/runs/<id>/episodes --------------------------------------------------------------


def run_of(request, run_id: str) -> HostedHarnessJob:
    """The caller's path-B run; any other run, or another organization's, is a 404."""
    try:
        key = uuid.UUID(str(run_id))
    except ValueError:
        key = None
    run: HostedHarnessJob | None = (
        rl_sessions.rl_scope(
            request,
            HostedHarnessJob.no_workspace_objects.filter(
                id=key,
                split=TaskSplit.TRAIN,
                payload__metadata__has_key="policy_endpoint",
            ),
            # A key bound to one environment reads only that environment's runs.
            "locked_version__environment_id",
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
    if (
        reward_definition is not None
        and reward_definition not in KNOWN_REWARD_DEFINITIONS
    ):
        return None, REWARD_DEFINITION_MISMATCH
    if status in REWARDS and not policy_calls:
        return None, POLICY_NOT_CALLED
    if status == "skipped":
        return None, "skipped"
    return REWARDS.get(status), None


def receipt_reward(
    receipt: Any,
    *,
    run: HostedHarnessJob | None = None,
    call_metadata: Mapping[str, Any] | None = None,
) -> tuple[float | None, str | None]:
    """Score a sealed receipt using the same graded outcome as run results.

    Unmeasured or proof-withheld trials earn no reward (``no_score`` /
    ``inconclusive``); agent-domain errored trials earn ``0.0``; platform-domain
    errored trials remain ungraded (``None``). Enforces ``harness_not_run`` when
    the run requested a CLI harness and the receipt reports none.
    """
    if receipt is None:
        return None, None
    from simulate.services.hosted_harness_ingestion import (
        graded_call_receipt,
        receipt_outcome_status,
    )

    raw_body = getattr(receipt, "body", None) or {}
    graded_body = (
        graded_call_receipt(call_metadata)
        if isinstance(call_metadata, Mapping)
        and isinstance(call_metadata.get("hosted_harness_receipt"), Mapping)
        else raw_body
    )
    if not isinstance(graded_body, Mapping):
        graded_body = raw_body
    call = graded_body.get("call") if isinstance(graded_body, Mapping) else None
    call = call if isinstance(call, Mapping) else {}
    failure = graded_body.get("failure") if isinstance(graded_body, Mapping) else None
    failure = failure if isinstance(failure, Mapping) else {}

    policy_calls = call.get("policy_calls")
    reward_definition = call.get("reward_definition")
    if (
        reward_definition is not None
        and reward_definition not in KNOWN_REWARD_DEFINITIONS
    ):
        return None, REWARD_DEFINITION_MISMATCH

    outcome = (
        receipt_outcome_status(dict(graded_body))
        if isinstance(graded_body, Mapping) and "status" in graded_body
        else str(getattr(receipt, "status", "") or "")
    )
    if outcome in ("no_score", "inconclusive"):
        return None, outcome
    cli_harness_requested = bool(
        ((getattr(run, "payload", None) or {}).get("metadata") or {}).get("cli_harness")
    )
    if cli_harness_requested and outcome in REWARDS:
        cli_meta = call.get("cli_harness")
        if (
            not isinstance(cli_meta, Mapping)
            or not str(cli_meta.get("harness") or "").strip()
        ):
            return None, HARNESS_NOT_RUN
    if outcome == "errored" and failure.get("domain") == "agent":
        if not policy_calls:
            return None, POLICY_NOT_CALLED
        return 0.0, None
    return reward(outcome, policy_calls, reward_definition)


def _provenance(run: HostedHarnessJob, task: str) -> dict[str, Any]:
    """What was scored: the locked environment and suite versions, by content hash."""
    lock = _locked(run)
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


MAX_EPISODES_WITH_TOOL_CALLS = 50
MAX_EPISODE_TRANSCRIPT_TURNS = 200
MAX_EPISODE_TRANSCRIPT_BYTES = 131_072
TRUNCATED_TRANSCRIPT_MARKER: dict[str, Any] = {
    "role": "system",
    "content": "[truncated]",
}


def _episode(
    run: HostedHarnessJob,
    execution,
    *,
    include_tool_calls: bool = False,
) -> dict[str, Any]:
    task = execution.source_scenario.scenario_key
    receipt = getattr(execution, "receipt", None)
    episode: dict[str, Any] = {
        "episode_id": str(execution.call_execution_id),
        "task_spec": task,
        "trial_index": execution.trial_index,
        "attempt_number": None,
        "attempt_id": None,
        "finished": receipt is not None,
        "reward": None,
        "grading": None,
        "transcript": None,
        "policy_calls": None,
        "harness": None,
        "tool_calls": None,
        "stop_reason": None,
    }
    if receipt is None:
        return episode
    body = receipt.body or {}
    call = body.get("call") or {}
    failure = body.get("failure") or {}
    from simulate.services.hosted_harness import (
        PLATFORM_FAILURE_DOMAINS,
        TERMINAL_JOB_STATES,
    )

    if (
        run.state not in TERMINAL_JOB_STATES
        and failure.get("domain") in PLATFORM_FAILURE_DOMAINS
    ):
        # The platform lost this attempt and the run will play it again: no result yet.
        episode["finished"] = False
        return episode
    raw_attempt = body.get("scenario_attempt")
    attempt_number = (
        raw_attempt
        if isinstance(raw_attempt, int)
        and not isinstance(raw_attempt, bool)
        and raw_attempt >= 1
        else None
    )
    raw_call_attempt_id = call.get("attempt_id")
    attempt_id: str | None = (
        raw_call_attempt_id.strip()
        if isinstance(raw_call_attempt_id, str) and raw_call_attempt_id.strip()
        else None
    )
    policy_calls = call.get("policy_calls")
    reward_definition = call.get("reward_definition")
    call_metadata = getattr(
        getattr(execution, "call_execution", None), "call_metadata", None
    )
    value, code = receipt_reward(receipt, run=run, call_metadata=call_metadata)
    harness_name, tool_calls_count, stop_reason = rl_harness.episode_harness_info(body)
    scored_definition = (
        reward_definition
        if code == REWARD_DEFINITION_MISMATCH and reward_definition
        else REWARD_DEFINITION
    )
    episode.update(
        attempt_number=attempt_number,
        attempt_id=attempt_id,
        reward=value,
        policy_calls=policy_calls,
        harness=harness_name,
        tool_calls=tool_calls_count,
        stop_reason=stop_reason,
        grading={
            "graded": value is not None,
            "status": receipt.status,
            "code": code or failure.get("code"),
            "detail": failure.get("message") or body.get("reason"),
            "reward_definition": scored_definition,
            "provenance": _provenance(run, task),
            # An episode with no label has no sub-goal outcomes to shape from either.
            "observations": _observations(body if value is not None else {}),
        },
        transcript=_transcript(
            execution.call_execution,
            include_tool_calls=include_tool_calls,
            max_turns=MAX_EPISODE_TRANSCRIPT_TURNS,
            max_bytes=MAX_EPISODE_TRANSCRIPT_BYTES,
        ),
    )
    return episode


def _transcript_entry_bytes(entry: dict[str, Any]) -> int:
    total = len(str(entry.get("role") or "").encode("utf-8")) + len(
        str(entry.get("content") or "").encode("utf-8")
    )
    if "tool_calls" in entry and entry["tool_calls"] is not None:
        total += len(
            json.dumps(entry["tool_calls"], default=str, separators=(",", ":")).encode(
                "utf-8"
            )
        )
    return total


def _cap_transcript(
    entries: list[dict[str, Any]],
    *,
    max_turns: int | None,
    max_bytes: int | None,
) -> list[dict[str, Any]]:
    if max_turns is None and max_bytes is None:
        return entries
    out: list[dict[str, Any]] = []
    used_bytes = 0
    truncated = False
    for entry in entries:
        if max_turns is not None and len(out) >= max_turns:
            truncated = True
            break
        entry_bytes = _transcript_entry_bytes(entry)
        if max_bytes is not None and used_bytes + entry_bytes > max_bytes:
            truncated = True
            break
        out.append(entry)
        used_bytes += entry_bytes
    if truncated:
        out.append(dict(TRUNCATED_TRANSCRIPT_MARKER))
    return out


def _transcript(
    call,
    *,
    include_tool_calls: bool = False,
    max_turns: int | None = None,
    max_bytes: int | None = None,
) -> list[dict[str, Any]]:
    """The episode's conversation. A hosted chat run stores it as chat messages, one row per
    exchange with each turn in ``content``; a spoken one as transcript lines."""
    prefetched = getattr(call, "_prefetched_objects_cache", {})
    transcripts_qs = (
        call.transcripts.all()
        if "transcripts" in prefetched
        else call.transcripts.order_by("start_time_ms", "id")
    )
    lines = [
        {"role": line.speaker_role, "content": line.content} for line in transcripts_qs
    ]
    if lines:
        return _cap_transcript(lines, max_turns=max_turns, max_bytes=max_bytes)
    out: list[dict[str, Any]] = []
    chat_qs = (
        call.chat_messages.all()
        if "chat_messages" in prefetched
        else call.chat_messages.order_by(*ChatMessageModel.TRANSCRIPT_ORDER)
    )
    for row in chat_qs:
        saw_tool_calls = False
        for item in row.content or []:
            if not isinstance(item, dict):
                continue
            kind = item.get("kind")
            if not include_tool_calls and kind in ("tool_calls", "tool_call_result"):
                continue
            entry: dict[str, Any] = {
                "role": item.get("role") or row.role,
                "content": item.get("content") or "",
            }
            if include_tool_calls:
                if kind:
                    entry["kind"] = kind
                if item.get("tool_calls") is not None:
                    entry["tool_calls"] = item.get("tool_calls")
                if kind == "tool_calls":
                    saw_tool_calls = True
            out.append(entry)
        if (
            include_tool_calls
            and not saw_tool_calls
            and getattr(row, "tool_calls", None)
        ):
            out.append(
                {
                    "role": row.role,
                    "content": "",
                    "kind": "tool_calls",
                    "tool_calls": row.tool_calls,
                }
            )
    return _cap_transcript(out, max_turns=max_turns, max_bytes=max_bytes)


def _episodes_queryset(run: HostedHarnessJob, *, finished: bool | None):
    from django.db.models import Q

    from simulate.models import HostedHarnessReceipt
    from simulate.services.hosted_harness import (
        PLATFORM_FAILURE_DOMAINS,
        TERMINAL_JOB_STATES,
    )

    executions = run.scenario_executions.select_related(
        "source_scenario", "receipt", "call_execution"
    )
    if finished is not None:
        platform_failed_ids = HostedHarnessReceipt.no_workspace_objects.filter(
            job=run,
            body__failure__domain__in=sorted(PLATFORM_FAILURE_DOMAINS),
        ).values("id")
        if finished is True:
            if run.state in TERMINAL_JOB_STATES:
                executions = executions.filter(receipt__isnull=False)
            else:
                executions = executions.filter(receipt__isnull=False).exclude(
                    receipt__id__in=platform_failed_ids
                )
        else:
            if run.state in TERMINAL_JOB_STATES:
                executions = executions.filter(receipt__isnull=True)
            else:
                executions = executions.filter(
                    Q(receipt__isnull=True) | Q(receipt__id__in=platform_failed_ids)
                )
    return executions


def _episodes_slice(
    run: HostedHarnessJob,
    executions,
    *,
    limit: int | None,
    offset: int,
    include_tool_calls: bool,
) -> list[dict[str, Any]]:
    default_limit = MAX_EPISODES_WITH_TOOL_CALLS if include_tool_calls else 100
    effective_limit = default_limit if limit is None else max(1, limit)
    if include_tool_calls:
        effective_limit = min(effective_limit, MAX_EPISODES_WITH_TOOL_CALLS)
    effective_offset = max(0, offset)
    row_cap = MAX_EPISODE_TRANSCRIPT_TURNS + 1
    bounded_transcripts = (
        CallTranscript.objects.annotate(
            _turn_num=Window(
                expression=RowNumber(),
                partition_by=[F("call_execution_id")],
                order_by=[F("start_time_ms").asc(), F("id").asc()],
            )
        )
        .filter(_turn_num__lte=row_cap)
        .order_by("start_time_ms", "id")
        .only("call_execution_id", "speaker_role", "content")
    )
    bounded_chat_messages = (
        ChatMessageModel.objects.annotate(
            _msg_num=Window(
                expression=RowNumber(),
                partition_by=[F("call_execution_id")],
                order_by=[
                    F(field).asc() for field in ChatMessageModel.TRANSCRIPT_ORDER
                ],
            )
        )
        .filter(_msg_num__lte=row_cap)
        .order_by(*ChatMessageModel.TRANSCRIPT_ORDER)
        .only(
            "call_execution_id",
            "role",
            "content",
            "tool_calls",
            "created_at",
            "receipt_ordinal",
        )
    )
    page = executions.prefetch_related(
        Prefetch("call_execution__transcripts", queryset=bounded_transcripts),
        Prefetch("call_execution__chat_messages", queryset=bounded_chat_messages),
    ).order_by("source_scenario__scenario_key", "trial_index", "id")[
        effective_offset : effective_offset + effective_limit
    ]
    return [
        _episode(run, execution, include_tool_calls=include_tool_calls)
        for execution in page
    ]


def episodes_page(
    run: HostedHarnessJob,
    *,
    finished: bool | None = None,
    limit: int | None = 100,
    offset: int = 0,
    include_tool_calls: bool = False,
) -> dict[str, Any]:
    executions = _episodes_queryset(run, finished=finished)
    total = executions.count()
    effective_offset = max(0, offset)
    rows = _episodes_slice(
        run,
        executions,
        limit=limit,
        offset=effective_offset,
        include_tool_calls=include_tool_calls,
    )
    has_more = effective_offset + len(rows) < total
    return {
        "episodes": rows,
        "total": total,
        "has_more": has_more,
        "next_offset": effective_offset + len(rows) if has_more else None,
    }


def episodes(
    run: HostedHarnessJob,
    *,
    finished: bool | None = None,
    limit: int | None = 100,
    offset: int = 0,
    include_tool_calls: bool = False,
) -> list[dict[str, Any]]:
    executions = _episodes_queryset(run, finished=finished)
    return _episodes_slice(
        run,
        executions,
        limit=limit,
        offset=offset,
        include_tool_calls=include_tool_calls,
    )


# --- the attempts list and stopping runs -----------------------------------------------------


def _path_b_runs():
    return HostedHarnessJob.no_workspace_objects.filter(
        split=TaskSplit.TRAIN, payload__metadata__has_key="policy_endpoint"
    )


def runs_of(
    request, env_name: str | None = None, *, limit: int = 100
) -> list[dict[str, Any]]:
    """The caller's path-B runs, newest first; ``env_name`` limits them to one environment."""
    runs = (
        rl_sessions.rl_scope(
            request,
            _path_b_runs(),
            "locked_version__environment_id",
        )
        .filter(locked_version__isnull=False)
        .select_related("locked_version__environment")
        .order_by("-created_at")
    )
    if env_name:
        env_ids = [
            env.id
            for env in HostedHarnessJob.no_workspace_objects.filter(
                id__in=runs.values_list(
                    "locked_version__environment_id", flat=True
                ).distinct()
            ).only("id", "name", "payload")
            if environment_name(env) == env_name
        ]
        if not env_ids:
            return []
        runs = runs.filter(locked_version__environment_id__in=env_ids)
    return [run_view(run) for run in runs[: max(1, limit)]]


def cancel_run(run: HostedHarnessJob) -> HostedHarnessJob:
    """Request cancellation of a path-B run; idempotent if already cancelling or terminal."""
    from simulate.services.hosted_harness import (
        RL_TRAINER_CANCELLED_REASON,
        request_cancellation,
    )
    from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

    if run.cancel_requested_at is None:
        run = request_cancellation(run, RL_TRAINER_CANCELLED_REASON)
    if run.state not in TERMINAL_JOB_STATES:
        try:
            cancel_hosted_harness_gateway_workflow(str(run.id))
        except Exception:
            logger.exception("rl_run_cancel_signal_failed", run_id=str(run.id))
    return run


def receipt_shows_policy_routed(body: dict[str, Any]) -> bool:
    """True when a single receipt body proves the run reached its policy endpoint."""
    from simulate.services.hosted_harness import PLATFORM_FAILURE_DOMAINS

    if body.get("status") == "skipped":
        return False
    failure = body.get("failure")
    if isinstance(failure, dict) and failure.get("domain") in PLATFORM_FAILURE_DOMAINS:
        return False
    call = body.get("call")
    if not isinstance(call, dict):
        return False
    policy_calls = call.get("policy_calls")
    return (
        isinstance(policy_calls, (int, float))
        and not isinstance(policy_calls, bool)
        and policy_calls > 0
    )


def mark_policy_routed_seen(run: HostedHarnessJob) -> None:
    """Record once on ``run.payload['metadata']`` that at least one routed receipt was seen
    so later receipts skip policy-routing receipt scans in O(1)."""
    from django.db import transaction

    payload = dict(run.payload or {})
    metadata = dict(payload.get("metadata") or {})
    if metadata.get("policy_routed_seen"):
        return
    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .only("id", "payload", "updated_at")
            .get(id=run.id)
        )
        locked_payload = dict(locked.payload or {})
        locked_metadata = dict(locked_payload.get("metadata") or {})
        if not locked_metadata.get("policy_routed_seen"):
            locked_metadata["policy_routed_seen"] = True
            locked_payload["metadata"] = locked_metadata
            locked.payload = locked_payload
            locked.save(update_fields=["payload", "updated_at"])
        run.payload = locked_payload


def fail_fast_if_policy_not_routed(
    run: HostedHarnessJob, *, remember_routed: bool = False
) -> HostedHarnessJob | None:
    """Cancel a Path B run early when its first finished non-platform-failed episodes record
    zero policy calls: ``policy_not_routed`` if no calls were attempted, or
    ``trainer_policy_unreachable`` if calls were attempted or the trainer policy was unreachable."""
    from django.db.models import Count, Q

    from simulate.models import HostedHarnessReceipt
    from simulate.services.hosted_harness import (
        PLATFORM_FAILURE_DOMAINS,
        RL_POLICY_NOT_ROUTED_REASON,
        RL_TRAINER_UNREACHABLE_REASON,
        request_cancellation,
    )
    from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

    metadata = (run.payload or {}).get("metadata") or {}
    if run.split != TaskSplit.TRAIN or "policy_endpoint" not in metadata:
        return None
    if metadata.get("policy_routed_seen"):
        return None
    if run.state in TERMINAL_JOB_STATES or run.cancel_requested_at is not None:
        return None
    has_routed = (
        HostedHarnessReceipt.no_workspace_objects.filter(
            job=run,
            body__call__policy_calls__gt=0,
        )
        .exclude(status="skipped")
        .exclude(body__failure__domain__in=sorted(PLATFORM_FAILURE_DOMAINS))
        .exists()
    )
    if has_routed:
        if remember_routed:
            mark_policy_routed_seen(run)
        return None
    platform_failed_ids = HostedHarnessReceipt.no_workspace_objects.filter(
        job=run,
        body__failure__domain__in=sorted(PLATFORM_FAILURE_DOMAINS),
    ).values("id")
    agent_ran = (
        Q(body__call__isnull=False)
        & ~Q(body__call=None)
        & ~Q(status="errored")
        & (Q(body__failure__isnull=True) | Q(body__failure=None))
    )
    bypass_filter = Q(body__failure__code="policy_bypassed")
    trainer_unreachable_filter = Q(body__failure__domain__in=("trainer", "policy")) | Q(
        body__failure__code=RL_TRAINER_UNREACHABLE_REASON
    )
    stats = (
        HostedHarnessReceipt.no_workspace_objects.filter(job=run)
        .exclude(status="skipped")
        .exclude(id__in=platform_failed_ids)
        .aggregate(
            agent_ran_count=Count("id", filter=agent_ran),
            routed_count=Count("id", filter=Q(body__call__policy_calls__gt=0)),
            attempted_count=Count(
                "id", filter=Q(body__call__policy_attempted_calls__gt=0)
            ),
            bypass_count=Count("id", filter=bypass_filter),
            trainer_unreachable_count=Count("id", filter=trainer_unreachable_filter),
        )
    )
    if (stats["routed_count"] or 0) > 0:
        if remember_routed:
            mark_policy_routed_seen(run)
        return None
    has_trainer_unreachable = (stats["trainer_unreachable_count"] or 0) > 0
    has_explicit_bypass = (stats["bypass_count"] or 0) > 0
    relevant_count = (
        (stats["agent_ran_count"] or 0)
        + (stats["trainer_unreachable_count"] or 0)
        + (stats["bypass_count"] or 0)
    )
    if not relevant_count:
        return None
    total_episodes = len(metadata.get("execution_manifest") or []) or int(
        run.scenario_count or 0
    )
    threshold = 1 if (has_explicit_bypass or total_episodes <= 1) else 2
    if relevant_count < threshold:
        return None
    reason = (
        RL_TRAINER_UNREACHABLE_REASON
        if (has_trainer_unreachable or (stats["attempted_count"] or 0) > 0)
        else RL_POLICY_NOT_ROUTED_REASON
    )
    cancelled = request_cancellation(run, reason)
    if cancelled.state not in TERMINAL_JOB_STATES:
        try:
            cancel_hosted_harness_gateway_workflow(str(cancelled.id))
        except Exception:
            logger.exception(
                "rl_run_policy_not_routed_cancel_failed", run_id=str(cancelled.id)
            )
    return cancelled


def _stoppable_runs():
    """Path B's train runs and the test runs of blind evaluations: both are stopped when the
    key that started them is revoked or their lock is unlocked."""
    from django.db.models import Q

    return HostedHarnessJob.no_workspace_objects.filter(
        Q(split=TaskSplit.TRAIN, payload__metadata__has_key="policy_endpoint")
        | Q(split=TaskSplit.TEST, payload__metadata__has_key="rl_test_eval")
    )


def stop_runs() -> dict[str, int]:
    """Stop live "train my model" runs whose key was disabled or deleted, or whose environment
    was unlocked: their episodes end cancelled, not scored. The sweep calls this with the
    sessions' own sweep. Returns how many runs each reason stopped."""
    from accounts.models.user import OrgApiKey
    from simulate.services.hosted_harness import (
        RL_KEY_REVOKED_CANCEL_REASON,
        RL_UNLOCKED_CANCEL_REASON,
        request_cancellation,
    )
    from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

    live_runs = list(
        _stoppable_runs()
        .filter(state__in=_ACTIVE_JOB_STATES)
        .select_related("locked_version")
    )
    if not live_runs:
        return {"rl_unlocked": 0, "rl_key_revoked": 0}
    unlocked = [
        run
        for run in live_runs
        if run.locked_version is not None and run.locked_version.unlocked_at is not None
    ]
    unlocked_ids = {run.id for run in unlocked}
    remaining_runs = [run for run in live_runs if run.id not in unlocked_ids]
    key_ids = {
        str(value)
        for run in remaining_runs
        if (value := ((run.payload or {}).get("metadata") or {}).get("rl_api_key_id"))
    }
    # A key that no longer exists (hard-deleted) is revoked too. Never scoped to a workspace
    # context: one left over from a request must not read a valid key as missing.
    usable_keys = (
        {
            str(key_id)
            for key_id in OrgApiKey.no_workspace_objects.filter(
                id__in=key_ids, enabled=True, deleted=False
            ).values_list("id", flat=True)
        }
        if key_ids
        else set()
    )
    revoked_keys = key_ids - usable_keys
    revoked = [
        run
        for run in remaining_runs
        if str(((run.payload or {}).get("metadata") or {}).get("rl_api_key_id") or "")
        in revoked_keys
    ]
    stopped = {"rl_unlocked": 0, "rl_key_revoked": 0}
    for runs, reason in (
        (unlocked, RL_UNLOCKED_CANCEL_REASON),
        (revoked, RL_KEY_REVOKED_CANCEL_REASON),
    ):
        for run in runs:
            run = request_cancellation(run, reason)
            stopped[reason] += 1
            if run.state in TERMINAL_JOB_STATES:
                continue
            try:
                cancel_hosted_harness_gateway_workflow(str(run.id))
            except Exception:
                # The run is already marked cleaning up; the gateway's own reconciler
                # finishes the cancel when the workflow can't be reached now.
                logger.exception("rl_run_cancel_signal_failed", run_id=str(run.id))
    return stopped


def _attempt_status(
    run: HostedHarnessJob, execution
) -> tuple[str, float | None, str | None]:
    """An episode's status as the attempts list shows it, its reward, and why it stopped."""

    receipt = getattr(execution, "receipt", None)
    value = None
    code = None
    if receipt is not None:
        call_metadata = getattr(
            getattr(execution, "call_execution", None), "call_metadata", None
        )
        value, code = receipt_reward(receipt, run=run, call_metadata=call_metadata)
    if value is not None:
        return "complete", value, None
    # A cancelled run's unfinished episodes also get a receipt with no reward: the cancel,
    # not grading, is why they have none.
    if (
        run.cancel_requested_at is not None
        or run.state == HostedHarnessJob.State.CANCELED
    ):
        return "cancelled", None, (run.cancel_reason or run.state)
    if receipt is not None:
        if code in ("no_score", "inconclusive"):
            return code, None, code
        return "grading_error", None, code
    if run.state in TERMINAL_JOB_STATES:
        return "cancelled", None, (run.cancel_reason or run.state)
    return "running", None, None


def receipt_reward_definition(execution) -> str | None:
    """The reward definition an episode's receipt names; none before receipts named one."""
    receipt = getattr(execution, "receipt", None)
    call = (getattr(receipt, "body", None) or {}).get("call")
    return call.get("reward_definition") if isinstance(call, dict) else None


def receipt_failure_reason(execution) -> str | None:
    """Why an episode's receipt carries no reward: its failure's code only. The failure's
    message is built from exception text and is never shown to the person."""

    receipt = getattr(execution, "receipt", None)
    failure = (receipt.body or {}).get("failure") if receipt is not None else None
    if not isinstance(failure, dict):
        return None
    return str(failure.get("code") or "").strip() or None


def attempt_rows(
    environment: HostedHarnessJob, *, limit: int = 50
) -> list[dict[str, Any]]:
    """The "train my model" episodes on one environment, as rows of the RL access attempts
    list: the same columns as a session's, plus the run they belong to. No transcript."""
    runs = (
        _path_b_runs()
        .filter(locked_version__environment=environment)
        .select_related("locked_version", "locked_version__environment_version")
        .prefetch_related(
            # Every run's episodes in one query, not one per run.
            Prefetch(
                "scenario_executions",
                queryset=HostedHarnessExecution.no_workspace_objects.select_related(
                    "source_scenario", "receipt", "call_execution"
                ).order_by("source_scenario__scenario_key", "trial_index"),
            )
        )
        .order_by("-created_at")[:limit]
    )
    rows: list[dict[str, Any]] = []
    for run in runs:
        lock = run.locked_version
        release = {
            "environment": {
                "name": environment_name(environment),
                "digest": lock.environment_version.hash,
            },
            "lock": lock.label,
            "reward_version": REWARD_DEFINITION,
        }
        for execution in run.scenario_executions.all():
            status, value, reason = _attempt_status(run, execution)
            receipt = getattr(execution, "receipt", None)
            rows.append(
                {
                    "kind": "train_my_model",
                    "session_id": None,
                    "run_id": str(run.id),
                    "episode_id": str(execution.call_execution_id),
                    "task": execution.source_scenario.scenario_key,
                    "split": run.split,
                    "release": release,
                    "reward_version": REWARD_DEFINITION,
                    "status": status,
                    "ended": None,
                    "reward": value,
                    "scored": status == "complete",
                    "grading": None,
                    "cancel_reason": reason,
                    "opened_at": run.created_at.isoformat() if run.created_at else None,
                    "finished_at": (
                        receipt.created_at.isoformat()
                        if receipt is not None and getattr(receipt, "created_at", None)
                        else None
                    ),
                    "ended_at": run.terminal_at.isoformat()
                    if run.terminal_at
                    else None,
                }
            )
    return rows


__all__ = [
    "HARNESS_NOT_RUN",
    "POLICY_NOT_CALLED",
    "POLICY_NOT_ROUTED",
    "POLICY_NOT_ROUTED_MESSAGE",
    "TRAINER_POLICY_UNREACHABLE",
    "TRAINER_POLICY_UNREACHABLE_MESSAGE",
    "POLICY_SECRET_ALIAS",
    "POLICY_SECRET_PURPOSE",
    "REWARD_DEFINITION",
    "REWARD_DEFINITION_MISMATCH",
    "cancel_run",
    "episodes",
    "fail_fast_if_policy_not_routed",
    "forget_ended_policy_keys",
    "policy_launch",
    "policy_model",
    "receipt_reward",
    "reward",
    "run_of",
    "run_view",
    "runs_of",
    "start_run",
]

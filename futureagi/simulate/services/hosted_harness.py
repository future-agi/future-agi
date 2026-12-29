from __future__ import annotations

import hashlib
import json
import secrets
import uuid
from collections.abc import Callable, Collection, Iterable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from functools import partial
from typing import TYPE_CHECKING, Any, Literal, TypeGuard

import structlog
from django.conf import settings
from django.db import transaction
from django.db.models import (
    BooleanField,
    Case,
    Exists,
    ExpressionWrapper,
    F,
    OuterRef,
    Q,
    QuerySet,
    Value,
    When,
)
from django.db.models.functions import Greatest
from django.utils import timezone

from simulate.constants.hosted_harness import DELETE_CANCEL_REASON, EGRESS_BLOCKED
from simulate.held_back_metadata import FULL_SCOPE_READ_AT
from simulate.models import (
    AgentFixRun,
    AgentVersion,
    CallExecution,
    EvidenceImport,
    HostedHarnessAttempt,
    HostedHarnessCleanupReceipt,
    HostedHarnessConversation,
    HostedHarnessEvent,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    TestExecution,
)
from simulate.models.hosted_harness import SEED_BITS
from simulate.services.agent_contracts import (
    approved_with_changes,
    seeded_from_reading,
    store_build_contract,
)
from simulate.services.agent_setup import AgentStoreError, store_agent
from simulate.services.alk_simulate_ingestion import (
    GROUPED_SCENARIOS_ORIGIN,
    HOSTED_HARNESS_RESULT_SINK,
    RESULT_SINK_KEY,
    ALKSimulateIngestionError,
    append_alk_sim_scenarios,
    create_alk_sim_call_execution_batch,
    create_alk_sim_test_execution,
    precreate_alk_sim_call_executions,
    provision_alk_sim_run_test,
    with_result_sink,
)
from simulate.services.canonical_json import (  # noqa: F401 - re-exported
    _json_value,
    _rfc3339,
    canonical_digest,
    canonical_json_bytes,
)
from simulate.services.hosted_harness_key_retirement import (
    schedule_job_sandbox_key_retirement,
)
from simulate.services.regrade_snapshot import (
    GRADING_SNAPSHOT_KEY,
    build_grading_snapshot,
)
from simulate.services.scoring_status import (
    TRANSPORT_RUN_STATUSES,
    settle_run_after_commit,
)
from simulate.tasks.alk_sim import dispatch_worker_read
from simulate.types import is_worker_subject
from simulate.utils.processing_outcomes import HARNESS_VERDICT_WITHHELD_KEY
from simulate.utils.websocket_notifications import (
    EnvironmentUpdateResource,
    schedule_environment_update,
)
from tfc.routers import primary_required
from tracer.services.observability_switch import (
    ObservabilityRefused,
    refusal_body,
    set_agent_observability,
)

if TYPE_CHECKING:
    from simulate.services.harness_capacity import WidthLimit
    from simulate.services.harness_readiness.selection import RunSelection
    from simulate.services.harness_versioning.assembly import CertifyLaunch

_CAPABILITY_SCHEMA_VERSION = "futureagi.harness-capabilities.v1"
HOSTED_JOB_SCHEMA_VERSION = "futureagi.harness-job.v1"
_TOKEN_TAIL_SECONDS = 120 + 300

logger = structlog.get_logger(__name__)


# A run gets at least this long a scenario, whatever its environment's own limit.
RUN_SECONDS_PER_SCENARIO = 360
# Grading reserve added on top of a CLI harness episode timeout_seconds.
CLI_HARNESS_GRADING_RESERVE_SECONDS = 180


def _run_seconds_per_scenario(metadata: Mapping[str, Any] | None) -> int:
    cli_harness = (metadata or {}).get("cli_harness")
    if isinstance(cli_harness, Mapping):
        raw_timeout = cli_harness.get("timeout_seconds")
        if (
            isinstance(raw_timeout, int)
            and not isinstance(raw_timeout, bool)
            and raw_timeout > 0
        ):
            return max(
                RUN_SECONDS_PER_SCENARIO,
                raw_timeout + CLI_HARNESS_GRADING_RESERVE_SECONDS,
            )
    return RUN_SECONDS_PER_SCENARIO


def run_max_duration_seconds(
    runtime_seconds: int,
    scenarios: int,
    slots: int = 1,
    *,
    seconds_per_scenario: int = RUN_SECONDS_PER_SCENARIO,
) -> int:
    """A run's time limit: its environment's, or ``seconds_per_scenario`` for each wave of
    ``slots`` scenarios running at once, when that is longer."""
    waves = -(-scenarios // max(1, slots))
    return max(runtime_seconds, waves * max(1, seconds_per_scenario))


def max_executions_per_run() -> int:
    """Most scenarios × trials one simulation run may have, wherever a run is sized."""
    return int(settings.HARNESS_MAX_EXECUTIONS_PER_RUN)


def resolve_run_slots(
    payload: Mapping[str, Any],
    *,
    environment: HostedHarnessJob | None = None,
    parallelism: int | None = None,
    fallback_on_error: bool = False,
) -> int:
    """Compute admitted sandbox slots shared by run-plan and run submission."""
    from simulate.services.public_benchmarks import benchmark_release_metadata

    effective_parallelism = parallelism
    if (
        effective_parallelism is None
        and environment is not None
        and benchmark_release_metadata(environment) is not None
    ):
        effective_parallelism = int(settings.HARNESS_MAX_WORLD_SLOTS)
    if effective_parallelism is not None:
        runtime = dict(payload.get("runtime") or {})
        runtime["parallelism"] = effective_parallelism
        effective_payload: Mapping[str, Any] = {**payload, "runtime": runtime}
    else:
        effective_payload = payload
    try:
        return max(
            1,
            admitted_slots(
                effective_payload, launch_snapshot_digest(effective_payload)
            ),
        )
    except ValueError:
        if fallback_on_error:
            return 1
        raise


def effective_max_executions_per_run(
    payload: Mapping[str, Any] | None = None,
    *,
    slots: int | None = None,
    environment: HostedHarnessJob | None = None,
    parallelism: int | None = None,
) -> int:
    """Most scenarios × trials one simulation run may submit under both the configured
    limit and the active sandbox provider's maximum lifetime."""
    from simulate.services.hosted_sandbox import sandbox_runtime_policy

    configured = max_executions_per_run()
    max_ttl_seconds = sandbox_runtime_policy().max_ttl_seconds
    if max_ttl_seconds is None:
        return configured
    if max_ttl_seconds <= 0:
        return 0
    if slots is None:
        effective_slots = (
            resolve_run_slots(
                payload,
                environment=environment,
                parallelism=parallelism,
                fallback_on_error=True,
            )
            if payload is not None
            else 1
        )
    else:
        effective_slots = slots
    effective_slots = max(1, effective_slots)
    provider_cap = (max_ttl_seconds // RUN_SECONDS_PER_SCENARIO) * effective_slots
    return min(configured, provider_cap)


def _validate_provider_runtime(
    environment_seconds: int,
    runtime_seconds: int,
    slots: int = 1,
    *,
    seconds_per_scenario: int = RUN_SECONDS_PER_SCENARIO,
) -> None:
    """Refuse runs whose derived lifetime cannot fit the selected sandbox plan."""
    from simulate.services.hosted_sandbox import sandbox_runtime_policy

    max_ttl_seconds = sandbox_runtime_policy().max_ttl_seconds
    if max_ttl_seconds is None:
        return
    if max_ttl_seconds <= 0:
        raise HostedHarnessError(
            "sandbox_requirements_unsupported",
            "sandbox provider maximum lifetime is not configured (set ALK_E2B_MAX_TTL_SECONDS)",
            status_code=422,
        )
    if runtime_seconds > max_ttl_seconds:
        guidance = (
            "reduce the environment runtime before submitting a run"
            if environment_seconds > max_ttl_seconds
            else f"select at most {max_ttl_seconds // max(1, seconds_per_scenario) * slots} executions (scenarios × trials)"
        )
        raise HostedHarnessError(
            "run_too_large",
            f"selected run requires {runtime_seconds} seconds, but the sandbox runtime limit "
            f"allows at most {max_ttl_seconds} seconds; {guidance}",
            status_code=400,
        )


def _active_attempt_budget_seconds(job: HostedHarnessJob) -> int:
    """Budget an active capability for authoring plus scenario execution."""

    authoring_seconds = max(
        0,
        int(
            getattr(
                settings,
                "ALK_HOSTED_AUTHORING_MAX_DURATION_SECONDS",
                3600,
            )
        ),
    )
    return authoring_seconds + int(job.payload["runtime"]["max_duration_seconds"])


class HostedHarnessError(Exception):
    def __init__(
        self,
        code: str,
        message: str,
        *,
        status_code: int = 400,
        retryable: bool = False,
        details: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code
        self.retryable = retryable
        # Extra fields an error's payload carries beside the standard three.
        self.details = details

    def as_dict(self) -> dict[str, Any]:
        return {
            **(self.details or {}),
            "error": self.code,
            "message": self.message,
            "retryable": self.retryable,
        }

    def headers(self) -> dict[str, str]:
        retry_after = (self.details or {}).get("retry_after")
        if (
            self.status_code == 429 or (self.status_code == 503 and self.retryable)
        ) and retry_after:
            return {"Retry-After": str(int(retry_after))}
        return {}


def still_stopping_error(
    kind: Literal["build", "customization"], message: str
) -> HostedHarnessError:
    """409 for an attempt or workflow that is still exiting; the client retries."""
    return HostedHarnessError(
        f"{kind}_still_stopping", message, status_code=409, retryable=True
    )


class SchedulerUnavailable(HostedHarnessError):
    """Admission failed in storage or the scheduler; retrying the same request is safe."""

    def __init__(self) -> None:
        super().__init__(
            "scheduler_unavailable",
            "Hosted harness scheduler is unavailable",
            status_code=503,
            retryable=True,
        )


def is_harness_refusal(error: BaseException) -> TypeGuard[HostedHarnessError]:
    """Whether ``error`` is a hosted harness refusal answered with a 4xx: an outcome
    of the request, to log below ERROR so it raises no error event."""
    return isinstance(error, HostedHarnessError) and 400 <= error.status_code < 500


class NothingToLaunch(HostedHarnessError):
    """register_attempt registered no attempt.

    ``attempt`` is the one a launch hands back for the workflow to poll
    instead, or None when the job has none (see LaunchStopped).
    """

    def __init__(
        self, attempt: HostedHarnessAttempt | None, code: str, message: str
    ) -> None:
        super().__init__(code, message, status_code=409)
        self.attempt = attempt


class LaunchStopped(NothingToLaunch):
    """A launch found the job stopped or settled with no attempt to hand back.

    The job had a Stop requested, or is terminal with no attempt. Nothing is
    acquired, provisioned or started; the workflow's launch-failure recovery
    finishes the stop. Raised after the sandbox was created (a Stop during the
    uploads), it keeps the guest from starting, and the launch deletes the sandbox.
    """

    def __init__(self) -> None:
        super().__init__(
            None,
            "launch_stopped",
            "the job was stopped before its attempt was launched",
        )


class RetryAlreadyDelivered(NothingToLaunch):
    """A retry found, when it registered, that every call it was to run had delivered its
    result since cleanup. The Run was settled from the attempt that delivered them, and
    no attempt is registered, so nothing runs or is charged again."""

    def __init__(self, attempt: HostedHarnessAttempt) -> None:
        super().__init__(
            attempt,
            "retry_already_delivered",
            "every call the retry was to run already delivered its result",
        )


class AlreadyLaunched(NothingToLaunch):
    """A launch found the job already settled, or its current attempt's guest already
    started: an earlier launch of the same step did that work, as when the workflow
    replays a launch whose response was lost. Registering again would run and charge
    those calls a second time."""

    def __init__(self, attempt: HostedHarnessAttempt) -> None:
        super().__init__(
            attempt,
            "attempt_already_launched",
            "the job's current attempt was already launched",
        )


class LaunchOutdated(HostedHarnessError):
    """The job has moved past this launch, which claims and registers nothing for it."""


def launch_superseded() -> LaunchOutdated:
    """Another launch of the same run took over. Retryable: a launch that begins now
    reads what that one did."""
    return LaunchOutdated(
        "launch_superseded",
        "Another launch of this run took over from this one",
        status_code=409,
        retryable=True,
    )


@dataclass(frozen=True)
class AttemptCapability:
    attempt: HostedHarnessAttempt
    token: str
    fence: str
    document: dict[str, Any]
    admitted_parallelism: int


def hash_secret(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def parallelism_w_gt_1_enabled(snapshot_digest: str | None) -> bool:
    """The ONE shared W>1 admission predicate (C4 §5, decisions D12/D23/D24).

    W>1 is admitted only when the ``HARNESS_PARALLELISM_ENABLED`` flag is truthy
    AND the selected guest runtime identifier is certified by
    ``HARNESS_PARALLEL_SNAPSHOT_DIGESTS``. In the dockerfile-mode dev lane
    (``ALK_DAYTONA_DOCKERFILE`` set) the digest half is skipped — that lane
    carries no meaningful registered digest — so W>1 needs the FLAG only. In the
    production snapshot lane an empty/unset digest FAILS CLOSED (never matches
    the allowlist). This single predicate backs both the ``register_attempt``
    authoritative gate and the create-time serializer / preflight advisory.
    """
    if not getattr(settings, "HARNESS_PARALLELISM_ENABLED", False):
        return False
    from simulate.services.hosted_sandbox import sandbox_runtime_policy

    if sandbox_runtime_policy().permits_unpinned_parallelism:
        return True
    digest = (snapshot_digest or "").strip()
    if not digest:
        return False
    allowlist = set(getattr(settings, "HARNESS_PARALLEL_SNAPSHOT_DIGESTS", ()) or ())
    return digest in allowlist


def guard_admission(
    requested: int | None, snapshot_digest: str | None
) -> tuple[int, WidthLimit | None]:
    """The W>1 guard's decision for a request: ``(admitted, reason)``, where reason
    says why fewer worlds were admitted (flag_off, image_not_certified, slot_limit)
    and is None when the request is admitted as asked."""
    value = requested or 1
    if value > 1 and not parallelism_w_gt_1_enabled(snapshot_digest):
        reason: WidthLimit = (
            "image_not_certified"
            if getattr(settings, "HARNESS_PARALLELISM_ENABLED", False)
            else "flag_off"
        )
        return 1, reason
    admitted = min(value, getattr(settings, "HARNESS_MAX_WORLD_SLOTS", 8), 8)
    return admitted, ("slot_limit" if admitted != value else None)


def clamp_parallelism(
    requested: int | None, snapshot_digest: str | None
) -> tuple[int, bool]:
    """Return ``(admitted, clamped)`` for a requested parallelism.

    A request of W>1 is admitted at 1 (``clamped=True``) whenever the shared
    predicate denies it (flag off OR digest unlisted). W<=1 is always admitted
    unchanged. The caller preserves the requested value separately so a later
    rerun re-evaluates against the then-current flag/digest.
    """
    admitted, reason = guard_admission(requested, snapshot_digest)
    return admitted, reason is not None


def admitted_slots(payload: Mapping[str, Any], snapshot_digest: str | None) -> int:
    """The worlds a job with this payload is granted on this image: its request, clamped by
    the W>1 guard and by the sandbox capacity the gateway selects."""
    return admission(payload, snapshot_digest)[0]


def admission(
    payload: Mapping[str, Any], snapshot_digest: str | None
) -> tuple[int, WidthLimit | None]:
    """``admitted_slots`` with the reason the guard or the sandbox gave for any cut."""
    from simulate.services.harness_capacity import configured_capacity

    requested = (payload.get("runtime") or {}).get("parallelism") or 1
    admitted, reason = guard_admission(requested, snapshot_digest)
    capacity = configured_capacity(payload)
    if capacity.parallelism < admitted:
        admitted, reason = capacity.parallelism, capacity.limited_by
    # A run with fewer scenarios than it asked worlds for needs no more worlds than
    # scenarios, so only a cut below that is a real limit.
    if admitted >= min(requested, int(payload.get("scenario_count") or 1)):
        reason = None
    return admitted, reason


def launch_snapshot_digest(payload: Mapping[str, Any]) -> str:
    """The image digest the gateway registers when it launches this payload."""
    from simulate.services.harness_capacity import configured_capacity
    from simulate.services.hosted_sandbox import sandbox_runtime_policy

    return (
        configured_capacity(payload).snapshot_digest or sandbox_runtime_policy().digest
    )


def find_replayed_job(
    organization,
    payload: dict[str, Any],
    *,
    idempotency_key: str,
    workspace=None,
    lock: bool = False,
    request_digest: str | None = None,
) -> HostedHarnessJob | None:
    """The job this idempotency key already made for the same request, if any."""
    request_digest = request_digest or canonical_digest(payload)
    # The organization-wide reservation outlives soft deletion. Check its
    # workspace and liveness before returning anything about the job.
    jobs = HostedHarnessJob._base_manager.filter(
        organization=organization,
        idempotency_key=idempotency_key,
    )
    existing = (jobs.select_for_update() if lock else jobs).first()
    if existing is None:
        return None
    if existing.workspace_id != getattr(workspace, "id", None):
        raise HostedHarnessError(
            "idempotency_conflict",
            "the idempotency key was already used in a different workspace",
            status_code=409,
        )
    if existing.deleted:
        raise HostedHarnessError(
            "idempotency_conflict", "the idempotency key is reserved", status_code=409
        )
    if existing.request_digest != request_digest:
        raise HostedHarnessError(
            "idempotency_conflict",
            "the idempotency key was already used for a different request",
            status_code=409,
        )
    return existing


def idempotency_lock_name(organization, idempotency_key: str) -> str:
    return f"harness-job:{organization.id}:{idempotency_key}"


def create_hosted_job(
    organization,
    payload: dict[str, Any],
    *,
    idempotency_key: str,
    workspace=None,
    on_create: Callable[[HostedHarnessJob], None] | None = None,
    request_digest: str | None = None,
    state: str = HostedHarnessJob.State.QUEUED,
    job_id: uuid.UUID | None = None,
) -> tuple[HostedHarnessJob, bool]:
    """Create the job, or return the one this idempotency key already made.

    ``on_create`` runs once inside the transaction, for a new job only.
    """
    from simulate.services.harness_agent_versions import advisory_xact_lock

    request_digest = request_digest or canonical_digest(payload)
    with transaction.atomic():
        # Same-key creates take turns, so a concurrent one replays the first's job.
        advisory_xact_lock(idempotency_lock_name(organization, idempotency_key))
        existing = find_replayed_job(
            organization,
            payload,
            idempotency_key=idempotency_key,
            workspace=workspace,
            lock=True,
            request_digest=request_digest,
        )
        if existing is not None:
            return existing, False

        run_id = payload.get("run_id") or uuid.uuid4()
        seed = payload.get("seed")
        if seed is None:
            seed = secrets.randbits(SEED_BITS)
        normalized = _json_value(payload)
        # Deployment policy must not change the submitted request's idempotency digest.
        artifacts = normalized["artifacts"]
        artifacts["max_artifact_bytes"] = max(
            artifacts.get("max_artifact_bytes", 0), settings.HARNESS_MAX_ARTIFACT_BYTES
        )
        normalized.update(
            {
                "schema_version": HOSTED_JOB_SCHEMA_VERSION,
                "job_id": None,
                "run_id": str(run_id),
                "execution": "hosted",
                "seed": seed,
            }
        )
        now = timezone.now()
        duration = normalized["runtime"]["max_duration_seconds"]
        job = HostedHarnessJob.no_workspace_objects.create(
            **({"id": job_id} if job_id is not None else {}),
            organization=organization,
            workspace=workspace,
            run_id=run_id,
            idempotency_key=idempotency_key,
            request_digest=request_digest,
            schema_version=HOSTED_JOB_SCHEMA_VERSION,
            payload=normalized,
            state=state,
            seed=seed,
            scenario_count=normalized["scenario_count"],
            artifact_level=normalized["artifacts"]["level"],
            max_artifact_bytes=normalized["artifacts"]["max_artifact_bytes"],
            deadline_at=now + timedelta(seconds=duration),
            content_updated_at=now,
            # Never taken from a payload or another job: only the creation of a build
            # made from a row recorded at build time marks it, in its ``on_create``.
            recorded_build_runtime=None,
            recorded_build_digest=None,
        )
        normalized["job_id"] = str(job.id)
        job.payload = normalized
        job.save(update_fields=["payload", "updated_at"])
        if on_create is not None:
            on_create(job)
        HostedHarnessConversation.no_workspace_objects.create(
            job=job,
            organization=organization,
            workspace=workspace,
            current_stage="reception",
        )
        return job, True


def run_idempotency_key(environment: HostedHarnessJob, idempotency_key: str) -> str:
    """The key a Run submitted with ``idempotency_key`` is stored under."""
    idempotency_digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
    return f"run:{environment.id}:{idempotency_digest}"


# The environment's own bookkeeping, which a job made from its payload must not carry:
# its build spend would be billed again and its markers would act on the new job.
RUN_DROPPED_METADATA = (
    FULL_SCOPE_READ_AT,
    "build_source_selection",
    "build_source_pin",
    "source_review_id",
    "source_review_documents",
    "source_review_receipt",
    "assigned_source_cases",
    "scenario_extend",
    "provided_bundle_recorded",
    "usage_limit",
    "harness_spend",
    "authoring_usage_reports",
    "usage_reports",
    "sandbox_runtime",
    "default_pairs",
    "default_pair_sealed",
    "conversation_checkpoints",
    "draft_saves",
    "draft_validation",
    "evidence_adds",
    "observability_refusal",
    "pending_agent_version_id",
    "build_inputs",
    "build_questions",
    "build_parked",
    "rejected_input_requests",
    "input_requests",
    "resume_point",
    "authoring_uncertified",
)


def create_selected_harness_run(
    environment: HostedHarnessJob,
    *,
    scenario_keys: list[str],
    trials: int,
    idempotency_key: str,
    rerun_of: HostedHarnessJob | None = None,
    picks: VersionPicks | None = None,
    fix_run: Any = None,
    seed: int | None = None,
    parallelism: int | None = None,
    verify: bool = False,
    coding_agent_key_id: str | None = None,
    for_agent_fix: bool = False,
    split: str | None = None,
    before_create_lock: Callable[[], None] | None = None,
    on_child_created: Callable[[HostedHarnessJob], None] | None = None,
    reproduce_import: Any = None,
    reproduce_chunk_index: int = 0,
    reproduce_case_ids: list[str] | None = None,
    extra_metadata: Mapping[str, Any] | None = None,
    max_credits: Decimal | int | None = None,
    apply_policy: bool = False,
    clamp_to_policy: bool = False,
    max_trials: int = 20,
    persona_id: Any = None,
) -> tuple[HostedHarnessJob, bool]:
    """Freeze and preallocate one selected-scenario Run for an authored environment.

    A rerun of a pinned run (``rerun_of``) keeps that run's pins; ``picks`` win over
    both, per piece. A ``fix_run`` marks the Run as one of its check runs, and
    ``verify`` as a verify of the environment's held-back cases. A Run a coding agent
    asks for (``coding_agent_key_id``) is stamped with its key, and a held-back case
    in it is refused as an unknown one. ``seed`` replaces the environment's and defaults
    to a fresh random seed when omitted; ``parallelism`` defaults to what the environment
    has. A ``split`` runs that split of the
    locked version of the pinned versions, the given scenarios or else all of it, and
    the Run records that locked version. ``extra_metadata`` is written into the Run's
    metadata as it is made (an RL path-B run's trainer endpoint).
    """

    if environment.environment_id is not None:
        raise HostedHarnessError(
            "environment_required",
            "simulation Runs can only be submitted from an authored environment",
            status_code=409,
        )
    if environment.state != HostedHarnessJob.State.COMPLETED:
        raise HostedHarnessError(
            "environment_not_ready",
            "environment authoring must complete before simulations can run",
            status_code=409,
        )
    if environment.run_test is not None and environment.run_test.deleted:
        # Its results are hidden with it, so a new Run would never be readable.
        raise HostedHarnessError(
            "environment_not_ready",
            "the environment's run test was deleted",
            status_code=409,
        )
    metadata = dict((environment.payload or {}).get("metadata") or {})
    # A composition's snapshot is its immutable releases rather than an authoring archive.
    snapshot = metadata.get("authoring_object_key") or metadata.get(
        "release_composition"
    )
    if not environment.run_test_id or not snapshot:
        raise HostedHarnessError(
            "environment_snapshot_missing",
            "environment has no durable validated snapshot",
            status_code=409,
        )
    if coding_agent_key_id is not None:
        idempotency_key = f"coding-agent:{coding_agent_key_id}:{idempotency_key}"
    child_idempotency_key = run_idempotency_key(environment, idempotency_key)
    request = {
        "versions": [
            str(v) if v is not None else None for v in (picks or VersionPicks()).ids()
        ],
        "scenario_keys": scenario_keys,
        "trials": trials,
        "rerun_of": str(rerun_of.id) if rerun_of is not None else None,
        "fix_run": str(fix_run.id) if fix_run is not None else None,
        "seed": seed,
        "parallelism": parallelism,
        "verify": verify,
        "for_agent_fix": for_agent_fix,
    }
    if reproduce_import is not None:
        request["reproduce_import"] = str(reproduce_import.id)
    if split is not None:
        request["split"] = split
    if max_credits is not None:
        request["max_credits"] = max_credits
    if persona_id is not None:
        request["persona_id"] = str(persona_id)
    same_key = HostedHarnessJob.no_workspace_objects.filter(
        organization_id=environment.organization_id,
        idempotency_key=child_idempotency_key,
    )
    existing = same_key.first()
    if existing is not None and _replayed_run(existing, environment, request):
        _refuse_if_saved_telephony_paused(getattr(existing, "payload", None) or {})
        return existing, False
    from simulate.services.harness_provider import _refuse_paused_run

    # Every caller, before any write: a paused run would only fail at launch.
    _refuse_paused_run(
        environment,
        picks=picks,
        rerun_of=rerun_of,
        fix_run=fix_run,
        reproduce_import=reproduce_import,
    )
    # Resolved after the replay check, so replaying a run whose persona was later
    # deleted returns that run instead of persona_not_found.
    run_persona = (
        resolve_run_persona(environment, persona_id) if persona_id is not None else None
    )

    from simulate.services.harness_usage import resolve_run_limit

    resolved_max_credits = resolve_run_limit(
        environment.workspace_id,
        max_credits,
        apply_policy=apply_policy,
        voice=_resolve_scenario_modality(environment, {}) == "voice",
        clamp_to_policy=clamp_to_policy,
    )

    repeat_lock = existing.locked_version if existing is not None else None
    requested_keys = scenario_keys
    chosen_lock_id = None
    if split is not None:
        from simulate.services.harness_versioning.locked_versions import select_split

        # Before the checks and the readiness plan: a split's scenarios are its lock's.
        selection = select_split(
            environment,
            resolve_run_pins(
                environment,
                rerun_of=rerun_of,
                picks=picks,
                fix_run=fix_run,
                reproduce_import=reproduce_import,
            ),
            split,
            requested_keys,
            locked_version=repeat_lock,
        )
        chosen_lock_id, scenario_keys = (
            selection.locked_version.id,
            selection.scenario_keys,
        )
    if not scenario_keys:
        raise HostedHarnessError(
            "scenario_selection_empty",
            "select at least one scenario",
            status_code=400,
        )
    if len(scenario_keys) != len(set(scenario_keys)):
        raise HostedHarnessError(
            "scenario_selection_duplicate",
            "scenario selection must not contain duplicates",
            status_code=400,
        )
    if trials < 1 or trials > max_trials:
        raise HostedHarnessError(
            "trials_out_of_range",
            f"trials must be between 1 and {max_trials}",
            status_code=400,
        )
    from simulate.services.public_benchmarks import (
        benchmark_release_metadata,
        enforce_benchmark_run_repeats,
    )

    if not (extra_metadata or {}).get("policy_endpoint"):
        trials = enforce_benchmark_run_repeats(environment, trials)
    max_executions = max_executions_per_run()
    if len(scenario_keys) * trials > max_executions:
        raise HostedHarnessError(
            "run_too_large",
            f"a run allows up to {max_executions} calls (scenarios × repeats), and this"
            f" selection is {len(scenario_keys) * trials}; select fewer scenarios or"
            " lower the repeats",
            status_code=400,
        )
    from simulate.services.harness_agent_versions import (
        generated_value_names,
        values_gate,
    )
    from simulate.services.harness_versioning.pair_exclusions import (
        pair_exclusions,
        refuse_excluded_scenarios,
    )

    hidden_for_coder: tuple[str, ...] = ()
    if coding_agent_key_id is not None:
        from simulate.selectors.held_back import held_back

        chosen_hb = held_back(environment)
        if chosen_hb is not None:
            hidden_for_coder = chosen_hb.scenario_keys

    # Before the lock: reading the evidence may download an archive. When it cannot be
    # read, a repeated request is still answered with its run before refusing.
    unreadable: HostedHarnessError | None = None
    try:
        planned = _readiness_plan(
            environment,
            rerun_of=rerun_of,
            picks=picks,
            fix_run=fix_run,
            reproduce_import=reproduce_import,
            scenario_keys=scenario_keys,
            trials=trials,
            for_agent_fix=for_agent_fix or reproduce_import is not None,
        )
    except HostedHarnessError as exc:
        if exc.code != "readiness_unavailable":
            raise
        planned, unreadable = None, exc
    # Before the lock as well: the validation job it starts, and its dispatch, must commit
    # although the 409 it raises would roll the run's transaction back.
    released: set[str] = set()
    # Of the version the run resolves to: the names the test environment makes for it,
    # read from storage before the environment is locked.
    gated: Any = None
    generated: set[str] | None = None
    # The pins the unpaired browser check was made for before the lock, if it was.
    paired: ResolvedPins | None = None
    paired_contracts: dict[uuid.UUID, dict[str, Any] | None] = {}
    early_exclusions_pins: ResolvedPins | None = None
    if existing is None:
        early = resolve_run_pins(
            environment,
            rerun_of=rerun_of,
            picks=picks,
            fix_run=fix_run,
            reproduce_import=reproduce_import,
        )
        if split is None:
            early_exclusions_pins = early
            refuse_excluded_scenarios(
                scenario_keys,
                pair_exclusions(environment, pins=early),
                ignore=hidden_for_coder,
            )
        if early is not None:
            from simulate.services.harness_versioning.validation import (
                require_pair_runnable,
            )

            if early.runtime is not None:
                gated = early.runtime.agent_version_id
                generated = generated_value_names(gated)
            # Refused before any validation starts, as a failed or validating
            # pairing is.
            values_gate(early.runtime, generated=generated)
            # Once, here, before the lock: it reads the agent's contract from storage.
            refuse_unpaired_pins(
                environment,
                early,
                rerun_of=rerun_of,
                cached_contracts=paired_contracts,
            )
            paired = early
            if planned is not None:
                require_pair_runnable(environment, early)
        if planned is not None:
            released = _validate_unproved_pair(
                environment, planned, early, scenario_keys
            )

    with transaction.atomic():
        if before_create_lock is not None:
            before_create_lock()
        from simulate.services.harness_usage import (
            admit_harness_call_run,
            lock_org_usage_admission,
        )

        lock_org_usage_admission(str(environment.organization_id))
        try:
            environment = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=environment.id
            )
        except HostedHarnessJob.DoesNotExist as exc:
            raise HostedHarnessError(
                "environment_not_ready",
                "environment was deleted while submitting this Run",
                status_code=409,
            ) from exc
        locked_metadata = environment.payload.get("metadata") or {}
        if (
            environment.deleted
            or environment.state != HostedHarnessJob.State.COMPLETED
            or not environment.run_test_id
            or not (
                locked_metadata.get("authoring_object_key")
                or locked_metadata.get("release_composition")
            )
        ):
            raise HostedHarnessError(
                "environment_not_ready",
                "environment changed while submitting this Run",
                status_code=409,
            )
        # Another submission may have committed while readiness was being read.
        existing = same_key.first()
        if existing is not None and _replayed_run(existing, environment, request):
            return existing, False
        admit_harness_call_run(
            environment, as_harness_error=True, lock_already_held=True
        )
        idempotency_digest = hashlib.sha256(idempotency_key.encode()).hexdigest()
        resolved = resolve_run_pins(
            environment,
            rerun_of=rerun_of,
            picks=picks,
            fix_run=fix_run,
            reproduce_import=reproduce_import,
        )
        locked_version = None
        if split is not None:
            # Again under the lock, which locking or unlocking the pair takes too: the
            # pair may have been unlocked or relocked since the scenarios were chosen,
            # and the checks above were made for those.
            current = select_split(
                environment, resolved, split, requested_keys, locked_version=repeat_lock
            )
            if (
                current.locked_version.id != chosen_lock_id
                or current.scenario_keys != scenario_keys
            ):
                raise HostedHarnessError(
                    "split_changed",
                    "These versions were unlocked or locked again while the run"
                    " started. Start it again.",
                    status_code=409,
                )
            locked_version = current.locked_version
        if resolved is not None and existing is not None:
            _check_legacy_run(
                existing, environment, resolved, scenario_keys, trials, seed, split
            )
            return existing, False
        if resolved is not None:
            runtime = resolved.runtime
            if runtime is not None and runtime.agent_version_id != gated:
                # Its names were not read, and are not read under the lock.
                raise HostedHarnessError(
                    "environment_not_ready",
                    "environment changed while submitting this Run",
                    status_code=409,
                )
            values_gate(runtime, generated=generated)
        if unreadable is not None:
            raise unreadable
        if resolved is not None and (
            paired is None or not _same_pair(resolved, paired)
        ):
            # Checked before the lock unless the pins moved since, or were not resolved then.
            refuse_unpaired_pins(
                environment,
                resolved,
                rerun_of=rerun_of,
                cached_contracts=paired_contracts,
            )
        if split is None and (
            early_exclusions_pins is None
            or resolved is None
            or getattr(resolved.environment_version, "id", None)
            != getattr(early_exclusions_pins.environment_version, "id", None)
            or getattr(resolved.suite_version, "id", None)
            != getattr(early_exclusions_pins.suite_version, "id", None)
        ):
            refuse_excluded_scenarios(
                scenario_keys,
                pair_exclusions(environment, pins=resolved),
                ignore=hidden_for_coder,
            )
        if resolved is not None:
            from simulate.services.harness_versioning.validation import (
                require_pair_runnable,
            )

            # Before the pins are made: making them resets a failed bundle.
            require_pair_runnable(environment, resolved)
        run_keys = _held_back_checked(
            environment, planned, resolved, scenario_keys, released=released
        )
        pins = _pinned_versions(environment, resolved)
        if pins is None:
            registrations = list(
                HostedHarnessScenario.no_workspace_objects.filter(
                    job=environment, scenario_key__in=scenario_keys
                )
                .select_related("scenario", "dataset_row")
                .order_by("created_at", "id")
            )
        else:
            registrations = _member_registrations(environment, pins, scenario_keys)
        by_key = {
            registration.scenario_key: registration for registration in registrations
        }
        from simulate.selectors.held_back import HELD_BACK_METADATA_KEY, held_back

        if coding_agent_key_id is not None:
            chosen = held_back(environment)
            if chosen is None:
                from simulate.services.harness_verify import no_held_back

                raise no_held_back()
            # A held-back case reads as one the environment does not have, so the
            # refusal tells a coding agent no more than an unknown key would.
            for key in chosen.scenario_keys:
                by_key.pop(key, None)
        missing = [key for key in scenario_keys if key not in by_key]
        if missing and pins is not None:
            # A rerun of an environment or of an unpinned run selects keys the default
            # suite may have dropped since; a rerun of a pinned run keeps its suite.
            from simulate.services.harness_versioning.read import _label, _message_label

            suite_label = _message_label(_label(pins.suite_version.version_number))
            where = (
                "this environment's current scenarios; select from those it has now"
                if pins.suite_version.id == environment.suite_version_id
                else f"scenario version {suite_label};"
                " select from the scenarios that version has"
            )
            raise HostedHarnessError(
                "scenario_selection_unknown",
                ", ".join(missing)
                + (" is" if len(missing) == 1 else " are")
                + f" not in {where}",
                status_code=400,
            )
        if missing:
            raise HostedHarnessError(
                "scenario_selection_unknown",
                f"scenario keys do not belong to this environment: {missing}",
                status_code=400,
            )
        if pins is not None and pins.assembles:
            # A case readiness holds back (certification dropped it) is not sent, so it
            # is not refused either.
            _refuse_ungradable(pins, run_keys)
        from simulate.services.harness_tool_reach import refuse_production_only

        refuse_production_only(environment, pins, run_keys)

        manifest: list[dict[str, Any]] = []
        for scenario_key in run_keys:
            registration = by_key[scenario_key]
            for trial_index in range(1, trials + 1):
                execution_key = uuid.uuid5(
                    uuid.NAMESPACE_URL,
                    (
                        f"futureagi:harness-run:{environment.id}:"
                        f"{idempotency_digest}:{registration.id}:{trial_index}"
                    ),
                ).hex
                manifest.append(
                    {
                        "execution_key": execution_key,
                        "scenario_key": registration.scenario_key,
                        "scenario_id": str(registration.scenario_id),
                        "dataset_row_id": (
                            str(registration.dataset_row_id)
                            if registration.dataset_row_id
                            else None
                        ),
                        "trial_index": trial_index,
                    }
                )

        from simulate.services.harness_agent_versions import (
            apply_agent_version,
            own_credential_set,
        )

        child_payload = _resolved_surface_payload(environment, pins, rerun_of=rerun_of)
        if (
            pins is not None
            and pins.runtime is not None
            and own_credential_set(pins.runtime)
        ):
            # A version with its own credential set runs its own agent and source; a
            # legacy one mirrors the environment's payload.
            apply_agent_version(
                child_payload, pins.runtime, environment_id=environment.id
            )
        elif (
            pins is not None
            and pins.rerun_of is not None
            and rerun_of is not None
            and pins.agent_version_id == rerun_of.agent_version_id
        ):
            # The agent source and config the pinned bundle was built from.
            for name in ("source", "agent"):
                value = (rerun_of.payload or {}).get(name)
                if value:
                    child_payload[name] = json.loads(json.dumps(value))
        child_payload["scenario_count"] = len(manifest)
        runtime = child_payload["runtime"]
        if parallelism is None and benchmark_release_metadata(environment) is not None:
            # A locked benchmark's agent runs in its sandbox, in parallel worlds.
            parallelism = int(settings.HARNESS_MAX_WORLD_SLOTS)
        if parallelism is not None:
            runtime["parallelism"] = parallelism
        try:
            slots = resolve_run_slots(
                child_payload, environment=environment, parallelism=parallelism
            )
        except ValueError as exc:
            raise HostedHarnessError(
                "sandbox_capacity_unavailable", str(exc), status_code=503
            ) from exc
        environment_seconds = runtime["max_duration_seconds"]
        per_scenario = _run_seconds_per_scenario(extra_metadata)
        runtime["max_duration_seconds"] = run_max_duration_seconds(
            environment_seconds,
            len(manifest),
            slots,
            seconds_per_scenario=per_scenario,
        )
        _validate_provider_runtime(
            environment_seconds,
            runtime["max_duration_seconds"],
            slots,
            seconds_per_scenario=per_scenario,
        )
        if seed is not None:
            child_payload["seed"] = seed
        elif existing is not None:
            # A legacy unpinned replay compares its original payload digest; keep its seed.
            if existing.seed is not None:
                child_payload["seed"] = existing.seed
        else:
            child_payload["seed"] = secrets.randbits(SEED_BITS)
        child_metadata = child_payload.setdefault("metadata", {})
        # The run's payload never names which cases are held back; its sandbox still holds
        # every case of the suite.
        for key in (*RUN_DROPPED_METADATA, HELD_BACK_METADATA_KEY):
            child_metadata.pop(key, None)
        if coding_agent_key_id is not None:
            child_metadata["coding_agent_key_id"] = coding_agent_key_id
        # A legacy unpinned replay still compares its original payload digest.
        if existing is None:
            child_metadata["run_request"] = request
        child_metadata.update(extra_metadata or {})
        scenario_edits = (
            _scenario_edits(environment, registrations)
            if pins is None
            else _member_scenario_edits(pins, run_keys)
        )
        if run_persona is not None:
            scenario_edits = apply_run_persona_to_scenario_edits(
                scenario_edits, run_keys, run_persona
            )
        child_metadata.update(
            {
                "environment_job_id": str(environment.id),
                "simulation_only": True,
                "selected_scenario_keys": run_keys,
                "trials": trials,
                "scenario_edits": scenario_edits,
                **(
                    {"persona": run_persona, "persona_id": run_persona["id"]}
                    if run_persona is not None
                    else {}
                ),
            }
        )
        child_metadata.pop("requested_scenario_keys", None)
        if run_keys != list(scenario_keys):
            child_metadata["requested_scenario_keys"] = list(scenario_keys)
        if planned is not None and planned.plan is not None:
            child_metadata["readiness_selection"] = _released_view(
                planned.plan.view, planned.plan.held, released
            )
        if pins is not None:
            # Only the initial upload certifies the supplied archive. Runs assemble
            # their recorded pair, including explicit environment and suite picks.
            child_metadata.pop("provided_bundle", None)
            child_metadata["version_pins"] = pins.as_metadata()
            if pins.assembly is not None:
                child_metadata["assembly"] = pins.assembly.as_metadata()
            if pins.rerun_of is not None:
                child_metadata["rerun_of"] = pins.rerun_of
        child_payload.pop("job_id", None)
        child_payload.pop("run_id", None)

        from simulate.services.hosted_harness_ingress import (
            refuse_callbacks_without_ingress,
        )
        from simulate.services.phone_telephony import (
            refuse_disallowed_destination,
            refuse_excessive_dial_calls,
        )

        refuse_disallowed_destination(child_payload)
        refuse_excessive_dial_calls(child_payload, planned_calls=len(manifest))
        refuse_callbacks_without_ingress(child_payload)

        child, created = create_hosted_job(
            environment.organization,
            child_payload,
            idempotency_key=child_idempotency_key,
            workspace=environment.workspace,
            request_digest=canonical_digest(request) if existing is None else None,
        )
        if not created:
            return child, False

        scenario_ids = list(dict.fromkeys(entry["scenario_id"] for entry in manifest))
        test_execution = TestExecution.no_workspace_objects.create(
            run_test=environment.run_test,
            status=TestExecution.ExecutionStatus.PENDING,
            started_at=timezone.now(),
            total_scenarios=len(run_keys),
            trials=trials,
            scenario_ids=scenario_ids,
            total_calls=len(manifest),
            picked_up_by_executor=True,
            simulator_agent=environment.run_test.simulator_agent,
            # An environment without an agent pin runs the agent the run test
            # names, as before versioning.
            agent_definition=(
                pins.agent_version.agent_definition
                if pins is not None and pins.agent_version is not None
                else environment.run_test.agent_definition
            ),
            agent_version=(
                pins.agent_version
                if pins is not None and pins.agent_version is not None
                else unpinned_agent_version(environment)
            ),
            # The hosted harness records this execution's call results.
            execution_metadata=with_result_sink(
                {
                    "environment_job_id": str(environment.id),
                    "harness_job_id": str(child.id),
                    "selected_scenario_keys": run_keys,
                    "trials": trials,
                    **(
                        {"persona": run_persona, "persona_id": run_persona["id"]}
                        if run_persona is not None
                        else {}
                    ),
                    **(
                        {
                            GRADING_SNAPSHOT_KEY: build_grading_snapshot(
                                environment.run_test
                            )
                        }
                        if environment.run_test is not None
                        else {}
                    ),
                },
                HOSTED_HARNESS_RESULT_SINK,
            ),
        )
        call_ids = precreate_alk_sim_call_executions(
            test_execution, execution_manifest=manifest
        )
        calls = CallExecution.no_workspace_objects.filter(id__in=call_ids)
        calls_by_key = {
            (call.call_metadata or {}).get("harness_execution_key"): call
            for call in calls
        }
        if set(calls_by_key) != {entry["execution_key"] for entry in manifest}:
            raise HostedHarnessError(
                "run_preallocation_incomplete",
                "could not preallocate every selected scenario trial",
                status_code=500,
                retryable=True,
            )
        child_payload = dict(child.payload)
        child_metadata = dict(child_payload.get("metadata") or {})
        if child_metadata.get("release_composition"):
            from simulate.services.harness_releases import freeze_run_manifest

            child_metadata["run_manifest"] = freeze_run_manifest(
                environment, child, scenario_keys=run_keys, trials=trials
            )
            child_payload["metadata"] = child_metadata
            child.payload = child_payload
        HostedHarnessExecution.no_workspace_objects.bulk_create(
            [
                HostedHarnessExecution(
                    job=child,
                    source_scenario=by_key[entry["scenario_key"]],
                    execution_key=entry["execution_key"],
                    trial_index=entry["trial_index"],
                    call_execution=calls_by_key[entry["execution_key"]],
                )
                for entry in manifest
            ]
        )
        child.environment = environment
        child.fix_run = fix_run
        child.verify_of = environment if verify else None
        child.run_test = environment.run_test
        child.max_credits = resolved_max_credits
        child.stage_outputs = list(environment.stage_outputs or [])
        child.bundle_digest = environment.bundle_digest
        child.test_execution = test_execution
        # A split run records its lock, pinned or not: a run of an environment started
        # from a prebuilt one has no pins, as its environment has no default pointers.
        child.split = split
        child.locked_version = locked_version
        pin_fields: list[str] = ["split", "locked_version"]
        if pins is not None:
            child.stage_outputs = pins.stage_outputs(child.stage_outputs)
            child.agent_version = pins.agent_version
            child.environment_version = pins.environment_version
            child.suite_version = pins.suite_version
            child.assembled_bundle = pins.assembled_bundle
            if planned is not None and planned.plan is not None:
                # The report the selection was decided from, not one read after this
                # run changed its inputs.
                child.capability_snapshot = planned.plan.report
                pin_fields.append("capability_snapshot")
            else:
                from simulate.services.harness_readiness import store_run_snapshot

                # Once committed: reading the evidence may download an archive, which
                # never happens under the environment's lock.
                transaction.on_commit(
                    partial(
                        store_run_snapshot,
                        child.id,
                        environment,
                        agent_version=pins.agent_version,
                        environment_version=pins.environment_version,
                        suite_version=pins.suite_version,
                        runtime=pins.runtime,
                        bundle=pins.assembled_bundle,
                    )
                )
            pin_fields += [
                "agent_version",
                "environment_version",
                "suite_version",
                "assembled_bundle",
            ]
        elif locked_version is None:
            from simulate.services.harness_releases import composition_of
            from simulate.services.harness_versioning.run_warnings import version_refs
            from simulate.services.harness_versioning.versions import (
                default_pair,
                versioning_enabled,
            )

            if versioning_enabled() and composition_of(environment) is not None:
                pair = default_pair(environment)
                if pair is not None:
                    refs = version_refs(
                        unpinned_agent_version(environment),
                        pair.environment,
                        pair.suite,
                    )
                    meta = dict((child.payload or {}).get("metadata") or {})
                    meta["release_versions"] = refs
                    child.payload = {**(child.payload or {}), "metadata": meta}
        from simulate.services.harness_releases import world_cache_value

        # The copied release samples keep their REAL marker through the save.
        copied_outputs = child.stage_outputs
        child.stage_outputs = world_cache_value(copied_outputs)
        child.save(
            update_fields=[
                "payload",
                "environment",
                "fix_run",
                "verify_of",
                "run_test",
                "max_credits",
                "test_execution",
                "updated_at",
                "stage_outputs",
                "bundle_digest",
                *pin_fields,
            ]
        )
        child.stage_outputs = copied_outputs
        if reproduce_import is not None:
            from simulate.models import EvidenceReproduceRun

            EvidenceReproduceRun.objects.get_or_create(
                run=child,
                defaults={
                    "evidence_import": reproduce_import,
                    "chunk_index": reproduce_chunk_index,
                    "case_ids": list(reproduce_case_ids or []),
                },
            )
        if on_child_created is not None:
            on_child_created(child)
        return child, True


@dataclass(frozen=True)
class _RunPins:
    """The versions a new run of a versioned environment is pinned to."""

    agent_version: Any
    environment_version: Any
    suite_version: Any
    members: dict[str, Any]
    agent_hash: str | None
    assembly: Any = None
    rerun_of: str | None = None
    agent_version_id: Any = None
    # The pinned agent version's side row.
    runtime: Any = None

    @property
    def assembled_bundle(self) -> Any:
        return self.assembly.bundle if self.assembly is not None else None

    @property
    def assembles(self) -> bool:
        """Whether the run replays or certifies an assembled bundle; a miss of the
        default pins runs them as before, unless their pair holds no sealed bundle."""
        from simulate.services.harness_versioning.assembly import certify_enabled

        return self.assembly is not None and (
            self.assembly.cached
            or (
                (not self.assembly.defaults or self.assembly.unsealed)
                and certify_enabled()
            )
        )

    def as_metadata(self) -> dict[str, Any]:
        pins = {
            "agent_version_id": (
                str(self.agent_version.id) if self.agent_version is not None else None
            ),
            "environment_version_id": str(self.environment_version.id),
            "suite_version_id": str(self.suite_version.id),
            "agent_hash": self.agent_hash,
            "environment_hash": self.environment_version.hash,
            "suite_hash": self.suite_version.hash,
        }
        if self.assembly is not None:
            pins["assembly_key"] = self.assembly.key
        return pins

    def stage_outputs(self, current: list[Any]) -> list[Any]:
        """The run's stage outputs, with the pinned versions' authored snapshots in place.

        Only the kinds a chat save replaces are overlaid; the environment output keeps the
        sealed bundle's manifest the run replays.
        """
        return overlay_stage_outputs(
            current, pinned_stage_outputs(self.environment_version, self.suite_version)
        )


def pinned_stage_outputs(
    environment_version: Any, suite_version: Any
) -> dict[str, dict[str, Any]]:
    """The versions' authored snapshots of the kinds a chat save replaces, by kind."""
    from simulate.services.hosted_harness_conversation import _CHECKPOINT_STAGE_KINDS

    pinned: dict[str, dict[str, Any]] = {}
    for version in (environment_version, suite_version):
        for output in (version.documents or {}).get("stage_outputs") or []:
            if (
                isinstance(output, dict)
                and output.get("kind") in _CHECKPOINT_STAGE_KINDS
            ):
                pinned[output["kind"]] = output
    return pinned


def overlay_stage_outputs(
    current: list[Any], pinned: Mapping[str, Any], *, drop: Iterable[str] = ()
) -> list[Any]:
    """``current`` with each pinned kind in place; other kinds in ``drop`` are left out."""
    pinned = dict(pinned)
    dropped = set(drop) - set(pinned)
    kept = [
        (
            pinned.pop(item["kind"])
            if isinstance(item, dict) and item.get("kind") in pinned
            else item
        )
        for item in current
        if not (isinstance(item, dict) and item.get("kind") in dropped)
    ]
    return kept + list(pinned.values())


@dataclass(frozen=True)
class VersionPicks:
    """Versions a new run asks for in place of the environment's defaults."""

    agent_version_id: Any = None
    environment_version_id: Any = None
    suite_version_id: Any = None

    @property
    def chosen(self) -> bool:
        return any(self.ids())

    def ids(self) -> tuple[Any, Any, Any]:
        return (
            self.agent_version_id,
            self.environment_version_id,
            self.suite_version_id,
        )


@dataclass(frozen=True)
class ResolvedPins:
    """The versions a new run resolves to, read without writing anything."""

    agent_version: Any
    environment_version: Any
    suite_version: Any
    runtime: Any
    # The pinned agent id, kept when its version was soft-deleted since.
    agent_version_id: Any
    defaults: bool
    # Whether the combination's bundle is cached; ``None`` without an agent side row.
    cached: bool | None
    rerun_of: str | None = None
    # The defaults' pair holds no sealed bundle, so a run of them certifies it.
    unsealed: bool = False
    # The cache key a rerun keeps from its source; others are computed from the agent.
    assembly_key: str | None = None


def _source_bundle(environment: HostedHarnessJob, source: HostedHarnessJob) -> Any:
    """The cache row a rerun's source was bound to, read as recorded: the facts its
    key was made from may have changed in the environment since."""
    from simulate.models import HarnessAssembledBundle

    if not source.assembled_bundle_id:
        return None
    return HarnessAssembledBundle._base_manager.filter(
        id=source.assembled_bundle_id, job_id=environment.id
    ).first()


def _replayable(bundle: Any) -> bool:
    from simulate.models import HarnessAssembledBundle

    return bundle.state == HarnessAssembledBundle.State.READY and bool(
        bundle.object_key
    )


@dataclass(frozen=True)
class _ReadinessPlan:
    """The cases readiness holds back from a run, for the pins it was read with;
    ``plan`` is ``None`` when readiness refused the selection (the run refuses it too)."""

    pins: tuple[Any, Any, Any]
    plan: Any


def _pin_tuple(resolved: ResolvedPins | None) -> tuple[Any, Any, Any] | None:
    return None if resolved is None else _pins(resolved)


def _pins(resolved: ResolvedPins) -> tuple[Any, Any, Any]:
    return (
        resolved.agent_version_id,
        getattr(resolved.environment_version, "id", None),
        getattr(resolved.suite_version, "id", None),
    )


def _readiness_plan(
    environment: HostedHarnessJob,
    *,
    rerun_of: HostedHarnessJob | None,
    picks: VersionPicks | None,
    fix_run: Any = None,
    reproduce_import: Any = None,
    scenario_keys: list[str],
    trials: int,
    for_agent_fix: bool = False,
) -> _ReadinessPlan | None:
    """Which requested cases this run's pairing holds back; ``None`` when runs are not
    pinned to versions or the selection is refused (the run refuses it too).

    Raises:
        HostedHarnessError: 503 ``readiness_unavailable`` (retryable) when readiness
            cannot be read: a new run never goes out unchecked. Re-running calls of a
            finished run (``rerun_calls_in_run``) reuses that run's pairing and its check.
    """
    from simulate.services.harness_readiness import Pairing, select_for_run

    # The pins the run itself resolves: a fix's or evidence reproduce's check run
    # may pick the private version built for it.
    resolved = resolve_run_pins(
        environment,
        rerun_of=rerun_of,
        picks=picks,
        fix_run=fix_run,
        reproduce_import=reproduce_import,
    )
    if resolved is None:
        return None
    pairing = Pairing(
        environment=environment,
        agent_version=resolved.agent_version,
        environment_version=resolved.environment_version,
        suite_version=resolved.suite_version,
        runtime=resolved.runtime,
    )
    try:
        plan = select_for_run(
            pairing,
            keys=scenario_keys,
            trials=trials,
            # An agent fix's own runs measure the cases it wrote for the fix; readiness still gates them.
            lifecycle_gate=fix_run is None and not for_agent_fix,
        )
    except HostedHarnessError as exc:
        if exc.status_code != 400:
            raise
        return _ReadinessPlan(pins=_pins(resolved), plan=None)
    except Exception as exc:
        logger.exception(
            "harness_run_readiness_unavailable", environment_id=str(environment.id)
        )
        raise HostedHarnessError(
            "readiness_unavailable",
            "Couldn't read this pairing's readiness, so no run was created."
            " Try again in a moment.",
            status_code=503,
            retryable=True,
        ) from exc
    return _ReadinessPlan(pins=_pins(resolved), plan=plan)


def _validate_unproved_pair(
    environment: HostedHarnessJob,
    planned: _ReadinessPlan | None,
    resolved: ResolvedPins | None,
    scenario_keys: list[str],
) -> set[str]:
    """A pairing with no proofs on its versions: start a validation that proves it and ask
    for the run again, rather than refusing every case. Returns the keys to run unvalidated
    when the check cannot run here.

    Raises:
        HostedHarnessError: 409 ``pair_validating`` once the validation is started.
    """
    from simulate.models import HarnessAssembledBundle
    from simulate.services.harness_versioning import assembly, validation

    if (
        resolved is None
        or resolved.runtime is None
        or planned is None
        or planned.plan is None
    ):
        return set()
    # The run preview shows this same decision.
    step = planned.plan.view["next"]
    if step == "run_unvalidated":
        return set(scenario_keys)
    if step != "validate_first":
        return set()
    key = resolved.assembly_key or assembly.bundle_key(
        resolved.runtime, resolved.environment_version, resolved.suite_version
    )
    bundle = HarnessAssembledBundle._base_manager.filter(
        job_id=environment.id, assembly_key=key
    ).first()
    ready = bundle is not None and bundle.state == HarnessAssembledBundle.State.READY
    started = validation.start_validation(
        environment,
        resolved.agent_version,
        resolved.environment_version,
        resolved.suite_version,
        purpose="prove" if ready else "save",
    )
    if started is None:
        return set()
    if started.state == validation.CHECK_UNAVAILABLE:
        # As where validation cannot run: the cases run unvalidated and certify in the run's sandbox.
        return set(scenario_keys)
    if started.job is None:
        return set()
    deadline = validation.check_deadline(started.job)
    retry_after = max(60, int((deadline - timezone.now()).total_seconds()))
    raise HostedHarnessError(
        "pair_validating",
        "These versions are being validated. Run them again when it ends, at the latest in "
        f"{-(-retry_after // 60)} minutes.",
        status_code=409,
        retryable=True,
        details={
            "retry_after": retry_after,
            "check": {
                "job_id": str(started.job.id),
                "deadline_at": deadline.isoformat(),
            },
        },
    )


def _released_view(
    view: RunSelection, held: frozenset[str], released: set[str]
) -> RunSelection:
    """The run's selection view once cases held only for validation are released because
    validation cannot run here: they run, and the view says validation was not enforced."""
    freed = set(held) & set(released)
    if not freed:
        return view
    from simulate.services.harness_readiness.selection import NOT_VALIDATED_ROW

    still = [key for key in view["held_back"]["keys"] if key not in freed]
    by = dict(view["held_back"]["by"])
    left = by.pop(NOT_VALIDATED_ROW, 0) - len(freed)
    if left > 0:
        by[NOT_VALIDATED_ROW] = left
    reasons = dict(view["reasons"])
    if NOT_VALIDATED_ROW not in by:
        reasons.pop(NOT_VALIDATED_ROW, None)
    count = view["held_back"]["count"] - len(freed)
    released_view: RunSelection = {
        **view,
        "running": view["requested"] - count,
        "held_back": {
            **view["held_back"],
            "count": count,
            "keys": still,
            "by": by,
            "by_key": {
                key: row
                for key, row in view["held_back"].get("by_key", {}).items()
                if key not in freed
            },
        },
        "reasons": reasons,
        "validation": "not_enforced",
    }
    released_view["held_back"].pop("reason_by_key", None)
    if own := {
        key: text
        for key, text in view["held_back"].get("reason_by_key", {}).items()
        if key not in freed
    }:
        released_view["held_back"]["reason_by_key"] = own
    return released_view


def _held_back_checked(
    environment: HostedHarnessJob,
    planned: _ReadinessPlan | None,
    resolved: ResolvedPins | None,
    scenario_keys: list[str],
    *,
    released: frozenset[str] | set[str] = frozenset(),
) -> list[str]:
    """The requested keys the run sends: all but the ones readiness holds back.

    Raises:
        HostedHarnessError: 409 ``environment_not_ready`` when the pins or the evidence
            moved since readiness was read; 409 ``all_cases_blocked`` when every case
            is held back.
    """
    if planned is None and resolved is None:
        return list(scenario_keys)
    # Pins that appeared or moved after readiness was read were never checked.
    if planned is None or resolved is None or planned.pins != _pin_tuple(resolved):
        raise _readiness_moved()
    if planned.plan is None:
        return list(scenario_keys)
    if planned.plan.revision != _evidence_revision(environment, resolved):
        raise _readiness_moved()
    held = set(planned.plan.held) - set(released)
    if held and all(key in held for key in scenario_keys):
        from simulate.services.harness_readiness import CATALOGUE
        from simulate.services.harness_readiness.selection import (
            LIFECYCLE_LABELS,
            NOT_VALIDATED_ROW,
        )

        labels = {one.id: one.label for one in CATALOGUE}
        labels["scenario_dropped"] = "Certification"
        labels.update(LIFECYCLE_LABELS)
        labels["worker_limits"] = "Worker limits"
        labels.update(
            {
                f"worker:{one['worker_id']}": one["name"]
                for one in planned.plan.report["workers"]
            }
        )
        reasons = planned.plan.view["reasons"]
        named = "; ".join(
            f"{labels.get(row, row)}: {reason}" for row, reason in reasons.items()
        )
        unvalidated = NOT_VALIDATED_ROW in reasons
        raise HostedHarnessError(
            "all_cases_blocked",
            "No run was created: every selected case is held back"
            + (f" ({named})" if named else "")
            + ". Fix it, or select cases it does not hold back."
            + (" Validate scenarios to run them." if unvalidated else ""),
            status_code=409,
            details={
                "selection": planned.plan.view,
                **({"action": "validate_scenarios"} if unvalidated else {}),
            },
        )
    return [key for key in scenario_keys if key not in held]


def _readiness_moved() -> HostedHarnessError:
    return HostedHarnessError(
        "environment_not_ready",
        "environment changed while submitting this Run; submit it again",
        status_code=409,
        retryable=True,
    )


def _evidence_revision(environment: HostedHarnessJob, resolved: ResolvedPins) -> str:
    from simulate.services.harness_readiness import Pairing, evidence_revision

    return evidence_revision(
        Pairing(
            environment=environment,
            agent_version=resolved.agent_version,
            environment_version=resolved.environment_version,
            suite_version=resolved.suite_version,
            runtime=resolved.runtime,
        )
    )


def requested_scenario_keys(metadata: dict) -> list[str]:
    """The scenario keys a run was asked for. ``selected_scenario_keys`` holds the ones it
    ran; a run that held some back keeps the original request in ``requested_scenario_keys``."""
    return list(
        metadata.get("requested_scenario_keys")
        or metadata.get("selected_scenario_keys")
        or []
    )


def all_run_keys(
    environment: HostedHarnessJob,
    *,
    picks: VersionPicks | None = None,
    hidden: Iterable[str] = (),
) -> list[str]:
    """Every scenario a run of these picks can select, in suite order.

    The pinned suite version's members, or the environment's registered scenarios
    without versioning; ``hidden`` ones (a coding agent's held-back cases) are left
    out. A run given these keys is planned, checked and created exactly as one given
    them by name.
    """
    from simulate.models import HarnessSuiteMember
    from simulate.services.harness_versioning.pair_exclusions import pair_exclusions

    resolved = resolve_run_pins(environment, rerun_of=None, picks=picks, fix_run=None)
    if resolved is not None:
        listed = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version=resolved.suite_version
        ).order_by("number", "scenario_key")
        found = list(listed.values_list("scenario_key", flat=True))
    else:
        scenarios = HostedHarnessScenario.no_workspace_objects.filter(
            job=environment
        ).order_by("created_at", "id")
        found = list(scenarios.values_list("scenario_key", flat=True))
    left_out = set(hidden) | set(pair_exclusions(environment, pins=resolved))
    ordered = dict.fromkeys(found)
    return [key for key in ordered if key not in left_out]


def _resolved_surface_payload(
    environment: HostedHarnessJob,
    pins: ResolvedPins | _RunPins | None,
    *,
    rerun_of: HostedHarnessJob | None = None,
) -> dict[str, Any]:
    """Return a deep copy of ``environment.payload`` with any rerun surface snapshot applied.

    Shared by ``refuse_unpaired_pins`` and ``create_selected_harness_run`` so the browser
    pairing guard always inspects the exact site list the run will execute with.
    """
    raw_payload = json.loads(json.dumps(getattr(environment, "payload", None) or {}))
    payload: dict[str, Any] = raw_payload if isinstance(raw_payload, dict) else {}
    if (
        pins is not None
        and getattr(pins, "rerun_of", None) is not None
        and rerun_of is not None
        and getattr(getattr(pins, "environment_version", None), "id", None)
        == getattr(rerun_of, "environment_version_id", None)
    ):
        rerun_payload = rerun_of.payload or {}
        for key in ("browser", "surface_overrides"):
            if key in rerun_payload:
                payload[key] = json.loads(json.dumps(rerun_payload[key]))
            else:
                payload.pop(key, None)
    return payload


def refuse_unpaired_pins(
    environment: HostedHarnessJob,
    pins: ResolvedPins | None,
    *,
    rerun_of: HostedHarnessJob | None = None,
    cached_contracts: dict[uuid.UUID, dict[str, Any] | None] | None = None,
) -> None:
    """Refuse pins that pair an agent needing a browser with an environment version naming no
    sites: only a compatible pair runs.

    It reads the pinned agent's stored contract, from storage, so a caller makes it once for a
    run's pins, before the row lock; only a recheck after the pins moved runs under it.
    """
    if pins is None:
        return
    from simulate.services.browser_sites import (
        browser_sites_at_pin,
        refuse_unpaired_browser_agent,
    )
    from simulate.services.browser_surface import (
        has_browser_runtime_environment,
        has_desktop_runtime_environment,
    )

    effective_payload = _resolved_surface_payload(environment, pins, rerun_of=rerun_of)
    refuse_unpaired_browser_agent(
        getattr(pins.agent_version, "id", None),
        browser_sites_at_pin(effective_payload),
        desktop_enabled=has_desktop_runtime_environment(effective_payload),
        browser_enabled=has_browser_runtime_environment(effective_payload),
        cached_contracts=cached_contracts,
    )


def _same_pair(one: ResolvedPins, other: ResolvedPins) -> bool:
    """Whether two resolutions pin the same agent and environment versions."""
    return (
        getattr(one.agent_version, "id", None),
        getattr(one.environment_version, "id", None),
    ) == (
        getattr(other.agent_version, "id", None),
        getattr(other.environment_version, "id", None),
    )


def exclude_from_suite(
    exclude: list[str] | None,
    *,
    include: list[str] | None,
    split: str | None = None,
    suite: Callable[[], list[str]],
) -> list[str] | None:
    """The scenarios a selection names: ``include`` when nothing is excluded, otherwise
    every ``suite`` key but ``exclude``, in suite order. An empty exclude is none.

    The run, run plan and readiness all select through here, so they agree.

    Raises:
        HostedHarnessError: 400 ``scenario_selection_conflict`` with ``include`` or a
            ``split``; ``scenario_selection_duplicate``, ``scenario_selection_unknown``
            (a key ``suite`` does not list, a hidden one included) or
            ``scenario_selection_empty`` when nothing is left.
    """
    if not exclude:
        return include
    if include is not None:
        raise HostedHarnessError(
            "scenario_selection_conflict",
            "select scenarios or exclude them, not both",
        )
    if split is not None:
        raise HostedHarnessError(
            "scenario_selection_conflict",
            "a split runs whole: leave out the excluded scenarios",
        )
    if len(exclude) != len(set(exclude)):
        raise HostedHarnessError(
            "scenario_selection_duplicate",
            "excluded scenarios must not contain duplicates",
        )
    keys = suite()
    known = set(keys)
    missing = [key for key in exclude if key not in known]
    if missing:
        raise HostedHarnessError(
            "scenario_selection_unknown",
            ", ".join(missing)
            + (" is" if len(missing) == 1 else " are")
            + " not in this scenario version",
        )
    left_out = set(exclude)
    selected = [key for key in keys if key not in left_out]
    if not selected:
        raise HostedHarnessError(
            "scenario_selection_empty", "select at least one scenario"
        )
    return selected


def resolve_run_pins(
    environment: HostedHarnessJob,
    *,
    rerun_of: HostedHarnessJob | None = None,
    picks: VersionPicks | None = None,
    fix_run: Any = None,
    reproduce_import: Any = None,
    credential_blob: bool = True,
    documents: bool = True,
) -> ResolvedPins | None:
    """The versions a new run would be pinned to, when versioning pins runs.

    Per piece a pick wins, then a rerun's kept pin, then the environment's default. A
    rerun keeps its source's pins when they can run: they are the defaults, their
    bundle is cached, or certifying is on; otherwise it runs the defaults. Picks that
    cannot run are refused rather than run as the defaults. Only a check run of
    ``fix_run`` may pick the suite version private to it. Without ``credential_blob``
    the agent's side row comes without its blob, for a caller that never runs it;
    without ``documents`` the version rows come without their documents.
    """
    from simulate.services.harness_versioning.assembly import (
        bundle_ready,
        certify_enabled,
    )
    from simulate.services.harness_versioning.versions import pins_runs

    chosen = picks is not None and picks.chosen
    if not pins_runs(environment):
        if chosen and not release_defaults_picked(environment, picks):
            raise HostedHarnessError(
                "version_not_pickable",
                "Versions can't be picked for this environment",
                status_code=422,
                details={"piece": None},
            )
        return None
    defaults = pin_ids(environment)
    source, loaded, kept = environment, None, None
    if (
        rerun_of is not None
        and rerun_of.environment_id == environment.id
        and rerun_of.environment_version_id is not None
        and rerun_of.suite_version_id is not None
    ):
        loaded = _load_pins(
            environment,
            rerun_of,
            credential_blob=credential_blob,
            documents=documents,
        )
        _, environment_version, suite_version, runtime = loaded
        kept = _source_bundle(environment, rerun_of)
        if pin_ids(rerun_of) == defaults or (
            runtime is not None
            and (
                certify_enabled()
                or (
                    _replayable(kept)
                    if kept is not None
                    else bundle_ready(
                        environment, runtime, environment_version, suite_version
                    )
                )
            )
        ):
            source = rerun_of
        else:
            loaded = None
            logger.info(
                "harness_rerun_pins_fallback",
                environment_id=str(environment.id),
                rerun_of=str(rerun_of.id),
            )
    ids = pin_ids(source)
    if chosen:
        _check_picks(
            environment,
            picks,
            defaults,
            fix_run=fix_run,
            reproduce_import=reproduce_import,
        )
        picked = tuple(
            pick or kept for pick, kept in zip(picks.ids(), ids, strict=True)
        )
        if picked != ids:
            ids, loaded = picked, None
    if loaded is None:
        loaded = load_ids(
            environment, ids, credential_blob=credential_blob, documents=documents
        )
    agent_version, environment_version, suite_version, runtime = loaded
    # A rerun of its source's very pins replays the bundle its source ran.
    if source is not rerun_of or ids != pin_ids(rerun_of) or runtime is None:
        kept = None
    cached = (
        (
            _replayable(kept)
            if kept is not None
            else bundle_ready(environment, runtime, environment_version, suite_version)
        )
        if runtime is not None
        else None
    )
    # An agent with the default's bundle key runs the default pair's sealed bundle.
    at_defaults = ids == defaults or replays_default_pair(environment, *ids)
    unsealed = at_defaults and default_pair_unsealed(environment)
    runnable = bool(cached) or (runtime is not None and certify_enabled())
    if unsealed and not runnable:
        raise HostedHarnessError(
            "version_not_runnable",
            (
                "These versions can't be run together yet"
                if runtime is None
                else "These versions haven't been prepared yet and building them is"
                " turned off"
            ),
            status_code=422,
        )
    if chosen and not at_defaults and not runnable:
        raise HostedHarnessError(
            "version_not_runnable",
            (
                "These versions can't be run together yet"
                if runtime is None
                else "These versions haven't been run together yet and building"
                " them is turned off"
            ),
            status_code=422,
        )
    return ResolvedPins(
        agent_version=agent_version,
        environment_version=environment_version,
        suite_version=suite_version,
        runtime=runtime,
        agent_version_id=ids[0],
        defaults=at_defaults,
        cached=cached,
        rerun_of=str(rerun_of.id) if source is rerun_of else None,
        unsealed=unsealed,
        assembly_key=kept.assembly_key if kept is not None else None,
    )


def release_defaults_picked(
    environment: HostedHarnessJob, picks: VersionPicks | None
) -> bool:
    """Whether every version picked for a run of an environment started from a prebuilt
    one is its default: the release-backed pair of the releases it runs, and the agent
    version its release is bound to. Its runs play those releases, so no other version
    can be picked, but the run dialog's picks of the defaults still run."""
    from simulate.services.harness_releases import composition_of
    from simulate.services.harness_versioning.versions import (
        default_pair,
        versioning_enabled,
    )

    if not versioning_enabled() or picks is None or composition_of(environment) is None:
        return False
    pair = default_pair(environment)
    if pair is None:
        return False
    bound = (
        environment.agent_version_id,
        getattr(environment.run_test, "agent_version_id", None),
    )
    for piece, requested, allowed in (
        ("agent", picks.agent_version_id, {str(one) for one in bound if one}),
        ("environment", picks.environment_version_id, {str(pair.environment.id)}),
        ("suite", picks.suite_version_id, {str(pair.suite.id)}),
    ):
        if requested is not None and str(requested) not in allowed:
            raise not_pickable(piece)
    return True


def default_pair_unsealed(environment: HostedHarnessJob) -> bool:
    """Whether the environment's default pair was made without a sealed bundle."""
    metadata = (environment.payload or {}).get("metadata") or {}
    return metadata.get("default_pair_sealed") is False


def replays_default_pair(
    environment: HostedHarnessJob,
    agent_version_id: Any,
    environment_version_id: Any,
    suite_version_id: Any,
) -> bool:
    """Whether a run of these versions replays the default pair's sealed bundle: the
    pair is the default and the agent has the default agent's bundle key."""
    from simulate.services.harness_versioning.assembly import same_bundle_agent

    return (
        (environment_version_id, suite_version_id)
        == (environment.environment_version_id, environment.suite_version_id)
        and environment_version_id is not None
        and not default_pair_unsealed(environment)
        and same_bundle_agent(
            agent_version_id, environment.agent_version_id, environment
        )
    )


def unpinned_agent_version(environment: HostedHarnessJob) -> Any:
    """The run test's agent version, else the environment's own for an agent made
    with environments, else its agent's current version (``current_agent_versions``)."""
    from simulate.services.harness_agent_versions import environment_owned

    run_test = environment.run_test
    if run_test is None or run_test.deleted:
        return environment.agent_version
    if run_test.agent_version is not None or run_test.agent_definition_id is None:
        return run_test.agent_version
    if environment_owned(run_test.agent_definition_id):
        return environment.agent_version
    return current_agent_versions([run_test.agent_definition_id]).get(
        run_test.agent_definition_id
    )


def current_agent_versions(definition_ids: Iterable[Any]) -> dict[Any, AgentVersion]:
    """The version an environment with no pin runs when its run test names none, per
    agent not made with environments: its active version, else its latest; with
    versioning on, never one with a credential set of its own: those are made for
    one environment. One query for any number of agents."""
    from django.db.models import Case, IntegerField, Value, When

    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_versioning.versions import versioning_enabled

    ids = {definition_id for definition_id in definition_ids if definition_id}
    if not ids:
        return {}
    environment_made = HarnessAgentVersionRuntime._base_manager.filter(
        agent_definition_id__in=ids, agent_payload__definition_owner="environment"
    ).values("agent_definition_id")
    versions = (
        AgentVersion.no_workspace_objects.filter(agent_definition_id__in=ids)
        .exclude(agent_definition_id__in=environment_made)
        .defer("configuration_snapshot")
    )
    if versioning_enabled():
        versions = versions.exclude(
            id__in=HarnessAgentVersionRuntime.no_workspace_objects.exclude(
                preflight_status=HarnessAgentVersionRuntime.PreflightStatus.LEGACY
            ).values("agent_version_id")
        )
    current = (
        versions.alias(
            _active=Case(
                When(status=AgentVersion.StatusChoices.ACTIVE, then=Value(1)),
                default=Value(0),
                output_field=IntegerField(),
            )
        )
        .order_by("agent_definition_id", "-_active", "-version_number")
        .distinct("agent_definition_id")
    )
    return {version.agent_definition_id: version for version in current}


def environment_agent_versions(
    environments: Iterable[HostedHarnessJob],
) -> dict[Any, Any]:
    """The agent version each environment runs: its pin, else the one
    ``unpinned_agent_version`` picks, read for all of them at once."""
    environments = list(environments)
    run_tests = {}
    for environment in environments:
        if environment.agent_version_id is None and environment.run_test_id is not None:
            run_test = environment.run_test
            if run_test is not None and not run_test.deleted:
                run_tests[environment.id] = run_test
    following = current_agent_versions(
        run_test.agent_definition_id
        for run_test in run_tests.values()
        if run_test.agent_version_id is None
    )
    versions: dict[Any, Any] = {}
    for environment in environments:
        run_test = run_tests.get(environment.id)
        if run_test is None:
            versions[environment.id] = environment.agent_version
        elif run_test.agent_version_id is not None:
            versions[environment.id] = run_test.agent_version
        else:
            versions[environment.id] = following.get(run_test.agent_definition_id)
    return versions


# Why a pick was refused, for the server log only: the response never says.
PICK_OUT_OF_LINEAGE = "out_of_lineage"
PICK_NOT_PASSED = "not_passed"
PICK_HELD_BY_OTHER_ENV = "held_by_other_env"
PICK_DISCARDED = "discarded"


def log_pick_refusal(job_id: Any, piece: str, reason: str) -> None:
    """One line per refused pick. The job id is its only identifier: no version
    id, name or other detail of the version refused."""
    logger.info(
        "harness_pick_refused",
        job_id=str(job_id),
        piece=piece,
        reason=reason,
    )


def not_pickable(
    piece: str, *, job_id: Any = None, reason: str | None = None
) -> HostedHarnessError:
    # Every refused pick of a piece reads the same, so its reason is not revealed.
    # The site that decides the refusal passes ``job_id`` and ``reason`` to log it
    # once; a site that only re-wraps a refusal already logged passes neither.
    if reason is not None:
        log_pick_refusal(job_id, piece, reason)
    return HostedHarnessError(
        "version_not_pickable",
        f"This {piece} version can't be picked for this environment",
        status_code=422,
        details={"piece": piece},
    )


def agent_version_pickable(environment: HostedHarnessJob, agent_id: Any) -> bool:
    """A live version of the environment's agent, in its workspace, whose check
    passed, or a legacy or pre-versioning one."""
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_versioning.read import agent_in_lineage

    if not agent_in_lineage(environment, agent_id):
        return False
    status = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=agent_id
        )
        .values_list("preflight_status", flat=True)
        .first()
    )
    return status is None or status in (
        HarnessAgentVersionRuntime.PreflightStatus.PASSED,
        HarnessAgentVersionRuntime.PreflightStatus.LEGACY,
    )


def require_active_pick(
    environment: HostedHarnessJob,
    piece: str,
    pick: Any,
    default: Any,
    *,
    run: bool = False,
    fix_run: Any = None,
    reproduce_import: Any = None,
) -> None:
    """Refuse an environment or suite version pick that is not one of this environment's active versions. The
    default is always pickable; for a ``run``, a suite or environment version private to a fix or reproduce
    import is pickable only by that owner's check runs."""
    from simulate.models import HarnessEnvironmentVersion, HarnessSuiteVersion
    from simulate.models.harness_versioning import VersionStatus

    if not pick or str(pick) == str(default):
        return
    model = HarnessEnvironmentVersion if piece == "environment" else HarnessSuiteVersion
    allowed_repro = reproduce_import is not None and (
        (
            piece == "suite"
            and str(pick)
            == str(getattr(reproduce_import, "check_suite_version_id", ""))
        )
        or (
            piece == "environment"
            and str(pick)
            == str(getattr(reproduce_import, "check_environment_version_id", ""))
        )
    )
    filters: dict[str, Any] = {
        "job": environment,
        "id": pick,
        "status": VersionStatus.ACTIVE,
    }
    if not (run and allowed_repro):
        filters["evidence_import__isnull"] = True
    if run and piece == "suite" and pick != getattr(fix_run, "suite_version_id", None):
        filters["fix_run__isnull"] = True
    if not model.no_workspace_objects.filter(**filters).exists():
        raise not_pickable(piece, job_id=environment.id, reason=PICK_OUT_OF_LINEAGE)


def _check_picks(
    environment: HostedHarnessJob,
    picks: VersionPicks,
    defaults: tuple[Any, Any, Any],
    *,
    fix_run: Any = None,
    reproduce_import: Any = None,
) -> None:
    """Refuse a pick that is not one of this environment's runnable versions.

    A pick of the default is the default, so a dialog that sends it back always runs. A
    suite version private to a fix or reproduce import is pickable by its own check runs alone.
    """
    from simulate.services.harness_agent_versions import require_agent_pick

    agent_id, environment_id, suite_id = picks.ids()
    require_active_pick(
        environment,
        "environment",
        environment_id,
        defaults[1],
        run=True,
        reproduce_import=reproduce_import,
    )
    require_active_pick(
        environment,
        "suite",
        suite_id,
        defaults[2],
        run=True,
        fix_run=fix_run,
        reproduce_import=reproduce_import,
    )
    if not agent_id or agent_id == defaults[0]:
        return
    require_agent_pick(
        environment,
        agent_id,
        refusal="This older agent version can't be run on its own",
    )


def job_pins(
    environment: HostedHarnessJob, job: HostedHarnessJob
) -> ResolvedPins | None:
    """The versions a run job was pinned to, read like a resolved run; ``None`` when
    it was not pinned.

    Whether they were the defaults and cached is read as the run recorded it when
    created, so a repeated request reads the same.
    """
    from simulate.services.harness_versioning.assembly import bundle_ready

    if job.environment_version_id is None or job.suite_version_id is None:
        return None
    ids = pin_ids(job)
    agent_version, environment_version, suite_version, runtime = load_ids(
        environment, ids
    )
    recorded = ((job.payload or {}).get("metadata") or {}).get("assembly") or {}
    defaults = recorded.get("defaults")
    cached = recorded.get("cached")
    return ResolvedPins(
        assembly_key=recorded.get("key") or None,
        unsealed=recorded.get("default_pair_sealed") is False,
        agent_version=agent_version,
        environment_version=environment_version,
        suite_version=suite_version,
        runtime=runtime,
        agent_version_id=ids[0],
        defaults=(
            defaults if isinstance(defaults, bool) else ids == pin_ids(environment)
        ),
        cached=(
            cached
            if isinstance(cached, bool) or runtime is None
            else bundle_ready(environment, runtime, environment_version, suite_version)
        ),
    )


def _version_key_conflict() -> HostedHarnessError:
    return HostedHarnessError(
        "idempotency_key_reused",
        "This request key was already used for a run of other versions; start a new run",
        status_code=409,
    )


def _without_parallelism(run_request):
    return {key: value for key, value in run_request.items() if key != "parallelism"}


def _replayed_run(
    existing: HostedHarnessJob, environment: HostedHarnessJob, request: dict[str, Any]
) -> bool:
    metadata = (existing.payload or {}).get("metadata") or {}
    original = metadata.get("run_request")
    if (
        existing.workspace_id != environment.workspace_id
        or existing.environment_id != environment.id
    ):
        raise HostedHarnessError(
            "idempotency_conflict", "the idempotency key is reserved", status_code=409
        )
    # Older children inherited arbitrary build metadata, but their digest was
    # computed over the whole payload, not a caller request.
    if (
        not isinstance(original, dict)
        or canonical_digest(original) != existing.request_digest
    ):
        return False
    if original.get("versions") != request["versions"]:
        raise HostedHarnessError(
            "idempotency_key_reused",
            "This idempotency key was used for a different request; use a fresh key.",
            status_code=409,
        )
    # Fix check runs derive parallelism from prior execution state. A degraded
    # baseline therefore legitimately replays with a different derived value;
    # explicit API requests must retain strict parallelism identity.
    if request.get("fix_run") is not None:
        differs = _without_parallelism(original) != _without_parallelism(request)
    else:
        differs = original != request
    if differs:
        raise HostedHarnessError(
            "idempotency_conflict",
            "the idempotency key was already used for a different request",
            status_code=409,
        )
    return True


def _check_legacy_run(
    existing: HostedHarnessJob,
    environment: HostedHarnessJob,
    resolved: ResolvedPins,
    scenario_keys: list[str],
    trials: int,
    seed: int | None,
    split: str | None,
) -> None:
    # By id, so an agent soft-deleted since still reads as the same pin; a run created
    # after the deletion pinned no agent.
    same_agent = existing.agent_version_id in (
        resolved.agent_version_id,
        getattr(resolved.agent_version, "id", None),
    )
    if not same_agent or pin_ids(existing)[1:] != (
        resolved.environment_version.id,
        resolved.suite_version.id,
    ):
        raise _version_key_conflict()
    metadata = (existing.payload or {}).get("metadata") or {}
    if (
        existing.workspace_id != environment.workspace_id
        or requested_scenario_keys(metadata) != scenario_keys
        or metadata.get("trials") != trials
        or (seed is not None and existing.seed != seed)
        or existing.split != split
    ):
        raise HostedHarnessError(
            "idempotency_conflict",
            "the idempotency key was already used for a different request",
            status_code=409,
        )


def _pinned_versions(
    environment: HostedHarnessJob, resolved: ResolvedPins | None
) -> _RunPins | None:
    """The versions a new run is pinned to, with its bundle's cache row.

    With the flag off a run is created exactly as before, versions or not, so turning
    versioning on is what changes which agent and suite a run uses. Call under the
    environment's lock: the cache row is created when the combination is new.
    """
    from simulate.models import HarnessSuiteMember
    from simulate.services.harness_versioning.assembly import run_assembly

    if resolved is None:
        return None
    members = {
        member.scenario_key: member
        for member in HarnessSuiteMember.no_workspace_objects.filter(
            suite_version=resolved.suite_version
        ).order_by("number", "scenario_key")
    }
    return _RunPins(
        agent_version=resolved.agent_version,
        environment_version=resolved.environment_version,
        suite_version=resolved.suite_version,
        members=members,
        agent_hash=resolved.runtime.hash if resolved.runtime is not None else None,
        assembly=run_assembly(
            environment,
            resolved.runtime,
            resolved.environment_version,
            resolved.suite_version,
            defaults=resolved.defaults,
            unsealed=resolved.unsealed,
            key=resolved.assembly_key,
        ),
        rerun_of=resolved.rerun_of,
        agent_version_id=resolved.agent_version_id,
        runtime=resolved.runtime,
    )


def pin_ids(job: HostedHarnessJob) -> tuple[Any, Any, Any]:
    return (job.agent_version_id, job.environment_version_id, job.suite_version_id)


def _load_pins(
    environment: HostedHarnessJob,
    source: HostedHarnessJob,
    *,
    credential_blob: bool = True,
    documents: bool = True,
) -> tuple[Any, Any, Any, Any]:
    """The agent, environment and suite versions ``source`` is pinned to, and the agent's
    side row."""
    return load_ids(
        environment,
        pin_ids(source),
        credential_blob=credential_blob,
        documents=documents,
    )


def load_ids(
    environment: HostedHarnessJob,
    ids: tuple[Any, Any, Any],
    *,
    credential_blob: bool = True,
    documents: bool = True,
) -> tuple[Any, Any, Any, Any]:
    """The agent, environment and suite versions of these ids, and the agent's side
    row with the facts it runs with in ``environment``: a shared legacy row stands
    for the environment's own. Without ``credential_blob`` the row's blob is unread;
    without ``documents`` the version rows' documents are."""
    from simulate.models import (
        AgentVersion,
        HarnessAgentVersionRuntime,
        HarnessEnvironmentVersion,
        HarnessSuiteVersion,
    )

    agent_version_id, environment_version_id, suite_version_id = ids
    environment_versions = HarnessEnvironmentVersion._base_manager.all()
    suite_versions = HarnessSuiteVersion._base_manager.all()
    if not documents:
        environment_versions = environment_versions.defer("documents")
        suite_versions = suite_versions.defer("documents")
    environment_version = environment_versions.get(id=environment_version_id)
    suite_version = suite_versions.get(id=suite_version_id)
    # A soft-deleted agent version is never pinned onto a run.
    agent_version = (
        AgentVersion.no_workspace_objects.select_related("agent_definition")
        .filter(id=agent_version_id)
        .first()
        if agent_version_id
        else None
    )
    if agent_version_id and agent_version is None:
        logger.warning(
            "harness_run_agent_pin_missing",
            environment_id=str(environment.id),
            agent_version_id=str(agent_version_id),
        )
    from simulate.services.harness_agent_versions import lent_side_row
    from simulate.services.harness_versioning.backfill import effective_runtime

    runtimes = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version=agent_version
    )
    if not credential_blob:
        runtimes = runtimes.defer("credential_blob").annotate(
            # Whether a discarded row was a legacy one, without reading its blob.
            blobless=ExpressionWrapper(
                Q(credential_blob__isnull=True) | Q(credential_blob=""),
                output_field=BooleanField(),
            )
        )
    # A row a build recorded is no row here unless this is the build made from it:
    # an environment pinned to the version before the record runs its own agent.
    runtime = (
        effective_runtime(environment, lent_side_row(environment, runtimes.first()))
        if agent_version is not None
        else None
    )
    return agent_version, environment_version, suite_version, runtime


WORKER_ONLY_UNGRADABLE_MESSAGE = (
    "This scenario only has worker sub-goals and no task sub-goal, so nothing about the task can be graded. "
    "Add at least one task sub-goal."
)


def has_sub_goal_catalogue(sub_goals: object) -> bool:
    """Whether an environment version's ``sub_goals`` document defines any named goals."""
    return isinstance(sub_goals, list) and any(
        isinstance(goal, dict) and goal.get("name") for goal in sub_goals
    )


def sub_goal_catalogue(sub_goals: object) -> frozenset[str]:
    """The task sub-goal names an environment version grades, from its ``sub_goals``
    document: a list of goal objects, each named by ``name``. Worker sub-goals
    (``subject`` starting with ``worker:``) never make a scenario gradable. Empty for
    a version recorded before the catalogue was, and for any other shape."""
    if not isinstance(sub_goals, list):
        return frozenset()
    return frozenset(
        str(goal["name"])
        for goal in sub_goals
        if isinstance(goal, dict)
        and goal.get("name")
        and not is_worker_subject(goal.get("subject"))
    )


def _goal_names(sub_goals: object) -> list[str] | None:
    """The goal names a scenario's ``sub_goals`` field gives: a list of goal objects,
    or of bare names as legacy members wrote them. None for a missing field or any
    other shape, which predates sub-goals."""
    if not isinstance(sub_goals, list):
        return None
    return [
        str(goal.get("name")) if isinstance(goal, Mapping) else str(goal)
        for goal in sub_goals
    ]


def is_worker_only_sub_goals(
    sub_goals: object,
    env_sub_goals: object = None,
) -> bool:
    """Whether ``sub_goals`` names at least one worker sub-goal and zero task sub-goals."""
    if not isinstance(sub_goals, list) or not sub_goals:
        return False
    worker_names: set[str] = set()
    if isinstance(env_sub_goals, Mapping):
        worker_names = {
            str(name)
            for name, goal in env_sub_goals.items()
            if isinstance(goal, Mapping) and is_worker_subject(goal.get("subject"))
        }
    elif isinstance(env_sub_goals, list):
        worker_names = {
            str(goal["name"])
            for goal in env_sub_goals
            if isinstance(goal, Mapping)
            and goal.get("name")
            and is_worker_subject(goal.get("subject"))
        }
    saw_goal = False
    for goal in sub_goals:
        saw_goal = True
        if isinstance(goal, Mapping):
            subject = goal.get("subject")
            name = str(goal.get("name") or "")
            if not (
                is_worker_subject(subject) or (not subject and name in worker_names)
            ):
                return False
        elif str(goal) not in worker_names:
            return False
    return saw_goal


def grades_nothing(
    sub_goals: object,
    catalogue: Collection[str],
    *,
    has_catalogue: bool | None = None,
) -> bool:
    """Whether a scenario's ``sub_goals`` name no task sub-goal of the catalogue, so a run
    cannot score it. A scenario without the field predates sub-goals and a pre-catalogue
    environment (``has_catalogue`` false) grades anything: neither is refused. The
    catalogue is any collection of task goal names, a mapping keyed by name included."""
    names = _goal_names(sub_goals)
    if has_catalogue is None:
        has_catalogue = bool(catalogue)
    if not has_catalogue or names is None:
        return False
    return not any(name in catalogue for name in names)


def refuse_ungradable_scenarios(
    scenarios: Iterable[tuple[str, object]],
    env_sub_goals: object,
    *,
    worker_only_only: bool = False,
) -> None:
    """Refuse scenarios that grade no task sub-goal of ``env_sub_goals``.

    When ``worker_only_only`` is true, only scenarios that name worker sub-goals and
    zero task sub-goals are refused.
    """
    catalogue = sub_goal_catalogue(env_sub_goals)
    has_catalogue = has_sub_goal_catalogue(env_sub_goals)
    worker_only_keys: list[str] = []
    ungradable_keys: list[str] = []
    for key, sub_goals in scenarios:
        if is_worker_only_sub_goals(sub_goals, env_sub_goals):
            worker_only_keys.append(key)
        elif (
            not worker_only_only
            and has_catalogue
            and grades_nothing(sub_goals, catalogue, has_catalogue=has_catalogue)
        ):
            ungradable_keys.append(key)
    if not worker_only_keys and not ungradable_keys:
        return
    parts: list[str] = []
    if worker_only_keys:
        parts.append(
            ", ".join(worker_only_keys)
            + (" only has" if len(worker_only_keys) == 1 else " only have")
            + " worker sub-goals and no task sub-goal, so nothing about the task can be graded. "
            + "Add at least one task sub-goal."
        )
    if ungradable_keys:
        parts.append(
            ", ".join(ungradable_keys)
            + (" grades" if len(ungradable_keys) == 1 else " grade")
            + " no sub-goal of this environment version, so the run cannot score it"
        )
    raise HostedHarnessError(
        "scenario_ungradable",
        " ".join(parts),
        status_code=422,
    )


def refuse_ungradable_suite_version(
    suite_version: Any,
    environment_version: Any,
    *,
    keys: Iterable[str] | None = None,
    worker_only_only: bool = True,
) -> None:
    """Refuse worker-only (or ungradable) scenarios in ``suite_version`` against ``environment_version``."""
    from simulate.models import HarnessSuiteMember

    if suite_version is None or environment_version is None:
        return
    key_filter = set(keys) if keys is not None else None
    qs = HarnessSuiteMember.no_workspace_objects.filter(suite_version=suite_version)
    if key_filter is not None:
        qs = qs.filter(scenario_key__in=key_filter)
    members = list(qs.values_list("scenario_key", "content"))
    if members:
        items: list[tuple[str, object]] = [
            (
                key,
                (content or {}).get("sub_goals")
                if isinstance(content, Mapping)
                else None,
            )
            for key, content in members
        ]
    else:
        docs = (suite_version.documents or {}).get("scenarios") or []
        items = [
            (
                str(doc.get("scenario_key") or doc.get("name") or ""),
                doc.get("sub_goals"),
            )
            for doc in docs
            if isinstance(doc, Mapping)
            and (
                key_filter is None
                or doc.get("scenario_key") in key_filter
                or doc.get("name") in key_filter
            )
        ]
    refuse_ungradable_scenarios(
        items,
        (environment_version.documents or {}).get("sub_goals"),
        worker_only_only=worker_only_only,
    )


def _refuse_ungradable(pins: _RunPins, scenario_keys: list[str]) -> None:
    """Refuse selected scenarios that grade no sub-goal of the pinned environment.

    Certifying drops them from the bundle, so the run could not play them. A member
    without a ``sub_goals`` field predates them and is left to the run.
    """
    raw_sub_goals = (pins.environment_version.documents or {}).get("sub_goals")
    refuse_ungradable_scenarios(
        (
            (
                key,
                ((pins.members[key].content or {}) if key in pins.members else {}).get(
                    "sub_goals"
                ),
            )
            for key in scenario_keys
        ),
        raw_sub_goals,
    )


def _member_registrations(
    environment: HostedHarnessJob, pins: _RunPins, scenario_keys: list[str]
) -> list[HostedHarnessScenario]:
    """The identity rows behind the selected members of the pinned suite.

    Only the pinned suite's scenarios can be selected. A member's row is loaded even if
    a later suite dropped it, and a member never given a platform scenario is bound
    first.
    """
    from simulate.services.hosted_harness_conversation import _bind_added_scenarios

    selected = [pins.members[key] for key in scenario_keys if key in pins.members]

    def load() -> list[HostedHarnessScenario]:
        return list(
            HostedHarnessScenario._base_manager.filter(
                job=environment, id__in=[member.scenario_id for member in selected]
            )
            .select_related("scenario", "dataset_row")
            .order_by("created_at", "id")
        )

    rows = load()
    if any(row.scenario_id is None for row in rows):
        # Binding gives the row a platform scenario and a row in the run test's grouped
        # dataset, which a run's calls are created from, even for a dropped member.
        try:
            _bind_added_scenarios(environment, rows)
        except HostedHarnessError as exc:
            if exc.code != "scenario_provision_failed":
                raise
            raise HostedHarnessError(
                "scenario_unavailable",
                "some selected scenarios can't be run: the environment's scenario"
                " dataset is missing its persona, situation or outcome column",
                status_code=409,
            ) from exc
        rows = load()
    if unbound := [row.scenario_key for row in rows if row.scenario_id is None]:
        raise HostedHarnessError(
            "scenario_unavailable",
            f"{', '.join(unbound)} can't be run yet; try again in a moment",
            status_code=409,
        )
    return rows


def serialize_run_persona(persona: Any) -> dict[str, Any]:
    """Serialize a saved Persona model instance into a run-metadata and scenario-edit dict."""
    data: dict[str, Any] = {
        "id": str(persona.id),
        "name": str(persona.name or "").strip(),
        "simulation_type": str(persona.simulation_type or "text"),
    }
    if persona.description:
        data["description"] = str(persona.description).strip()
    # These are JSON lists on the model, but the scenario persona types each as one
    # text value, so take the first entry the way Persona.to_voice_mapper_dict does.
    # languages stays a list (the scenario persona types it list[str]).
    for field in (
        "gender",
        "age_group",
        "location",
        "occupation",
        "personality",
        "communication_style",
        "accent",
    ):
        value = _first_persona_text(getattr(persona, field, None))
        if value:
            data[field] = value
    if data.get("occupation"):
        data["profession"] = data["occupation"]
    if persona.languages:
        data["languages"] = list(persona.languages)
    if persona.tone:
        data["tone"] = str(persona.tone).strip()
    if persona.verbosity:
        data["verbosity"] = str(persona.verbosity).strip()
    if persona.multilingual is not None:
        data["multilingual"] = bool(persona.multilingual)
    return data


def _first_persona_text(value: Any) -> str:
    """The first non-empty entry of a persona list field as text ("" if none)."""
    if isinstance(value, (list, tuple)):
        for entry in value:
            text = str(entry or "").strip()
            if text:
                return text
        return ""
    return str(value or "").strip()


def resolve_run_persona(
    environment: HostedHarnessJob, persona_id: Any
) -> dict[str, Any]:
    """Load a saved Persona visible to ``environment`` and verify channel compatibility."""
    from django.db.models import Q

    from simulate.models.agent_definition import AgentTypeChoices
    from simulate.models.persona import Persona
    from simulate.services.harness_environment import AGENT_TYPE_VOICE, agent_type

    ws_scope = Q(persona_type=Persona.PersonaType.SYSTEM) | Q(
        organization_id=environment.organization_id,
        workspace_id=environment.workspace_id,
    )
    if environment.workspace_id is not None:
        ws_scope |= Q(
            organization_id=environment.organization_id,
            workspace__isnull=True,
        )
    persona = (
        Persona.no_workspace_objects.filter(id=persona_id, deleted=False)
        .filter(ws_scope)
        .first()
    )
    if persona is None:
        raise HostedHarnessError(
            "persona_not_found",
            "Saved persona was not found in this workspace.",
            status_code=404,
        )
    env_channel = "voice" if agent_type(environment) == AGENT_TYPE_VOICE else "text"
    persona_channel = (
        "voice" if persona.simulation_type == AgentTypeChoices.VOICE else "text"
    )
    if persona_channel != env_channel:
        env_label = "voice" if env_channel == "voice" else "chat"
        persona_label = "voice" if persona_channel == "voice" else "chat"
        raise HostedHarnessError(
            "persona_channel_mismatch",
            f"Saved persona {persona.name!r} is for {persona_label} agents and "
            f"cannot run in a {env_label} environment.",
            status_code=400,
        )
    return serialize_run_persona(persona)


def apply_run_persona_to_scenario_edits(
    edits: Mapping[str, dict[str, Any]],
    run_keys: list[str],
    run_persona: Mapping[str, Any],
) -> dict[str, dict[str, Any]]:
    """Overlay a saved persona onto every selected scenario's persona edit."""
    merged: dict[str, dict[str, Any]] = {k: dict(v) for k, v in edits.items()}
    overlay = {
        k: v
        for k, v in run_persona.items()
        if k not in ("id", "simulation_type") and v not in (None, "", [])
    }
    for key in run_keys:
        entry = dict(merged.get(key) or {})
        base_persona = (
            dict(entry["persona"]) if isinstance(entry.get("persona"), dict) else {}
        )
        base_persona.update(overlay)
        entry["persona"] = base_persona
        merged[key] = entry
    return merged


def _member_scenario_edits(
    pins: _RunPins, scenario_keys: list[str]
) -> dict[str, dict[str, Any]]:
    """Each selected scenario's editable fields as the pinned suite holds them."""
    from simulate.services.harness_provider import HostedHarnessProvider

    fields = (
        HostedHarnessProvider._DESCRIPTIVE_FIELDS
        | HostedHarnessProvider._BEHAVIOURAL_FIELDS
    )
    edits: dict[str, dict[str, Any]] = {}
    for key in scenario_keys:
        member = pins.members.get(key)
        content = member.content if member is not None else None
        if not isinstance(content, dict):
            continue
        edit = {field: content[field] for field in fields if field in content}
        persona = content.get("persona")
        if isinstance(persona, dict):
            edit["persona"] = {
                name: value
                for name, value in persona.items()
                if name in HostedHarnessProvider._PERSONA_FIELDS
            }
        if edit:
            edits[key] = edit
    return edits


def _scenario_edits(
    environment: HostedHarnessJob, registrations: list[HostedHarnessScenario]
) -> dict[str, dict[str, Any]]:
    """Each selected scenario's editable fields as the environment holds them now."""
    from simulate.models import HostedHarnessStageOutput
    from simulate.services.harness_provider import HostedHarnessProvider
    from simulate.services.hosted_harness_gateway import _scenario_token

    suite = (
        HostedHarnessStageOutput.no_workspace_objects.filter(
            job=environment, kind="scenarios"
        )
        .values_list("data", flat=True)
        .first()
    ) or next(
        (
            one.get("data")
            for one in (environment.stage_outputs or [])
            if isinstance(one, dict) and one.get("kind") == "scenarios"
        ),
        None,
    )
    by_token = {
        token: one
        for one in (suite if isinstance(suite, list) else [])
        if isinstance(one, dict)
        for field in ("name", "scenario_key")
        if (token := _scenario_token(one.get(field)))
    }
    fields = (
        HostedHarnessProvider._DESCRIPTIVE_FIELDS
        | HostedHarnessProvider._BEHAVIOURAL_FIELDS
    )
    edits: dict[str, dict[str, Any]] = {}
    for registration in registrations:
        document = next(
            (
                by_token[token]
                for value in (
                    registration.name,
                    registration.scenario_key,
                    registration.folder,
                )
                if (token := _scenario_token(value)) in by_token
            ),
            None,
        )
        if document is None:
            continue
        edit = {field: document[field] for field in fields if field in document}
        persona = document.get("persona")
        if isinstance(persona, dict):
            edit["persona"] = {
                key: value
                for key, value in persona.items()
                if key in HostedHarnessProvider._PERSONA_FIELDS
            }
        if edit:
            edits[registration.scenario_key] = edit
    return edits


# Job payload metadata naming the executions an in-run re-run chose. Every later attempt
# of the job is that re-run (infrastructure retries included), so launch dispatches only
# these and the job's counters treat every other receipt as still current.
RERUN_EXECUTION_KEYS = "rerun_execution_keys"

# The failure domains of the platform's own infrastructure, connectivity or sync. A call
# one of them ended was interrupted, not failed by the agent: it is never charged, and a
# retry runs it again.
PLATFORM_FAILURE_DOMAINS = frozenset(
    {"infrastructure", "connectivity", "platform_sync"}
)


def _require_public_base_url() -> str:
    from simulate.services.hosted_harness_ingress import _public_base_url

    return _public_base_url(None, status_code=503)


def _refuse_if_saved_telephony_paused(saved_payload: dict[str, Any]) -> None:
    """Refuse a saved-run rerun or resume while platform telephony is paused."""
    from simulate.services.hosted_harness_gateway import _effective_connector
    from simulate.services.phone_telephony import (
        refuse_while_platform_telephony_paused,
    )

    credential_names = (saved_payload.get("agent") or {}).get("secret_refs") or {}
    refuse_while_platform_telephony_paused(
        saved_payload, _effective_connector(saved_payload, credential_names)
    )


def attempt_replaced(attempt: HostedHarnessAttempt, job: HostedHarnessJob) -> bool:
    """Whether a later attempt of ``job`` is registered, or the job was queued again for
    one: a Stop of the job is then no longer this attempt's to end."""
    return (
        attempt.attempt_number < job.current_attempt_number
        or attempt.attempt_number <= job.credentials_revoked_through
    )


def attempt_displaced(attempt: HostedHarnessAttempt, job: HostedHarnessJob) -> bool:
    """Whether ``job`` has moved past ``attempt``: the attempt is replaced, or a launch
    superseded it, which it does ahead of registering the attempt that follows."""
    superseded: bool = (
        getattr(attempt, "state", None) == HostedHarnessAttempt.State.SUPERSEDED
    )
    return superseded or attempt_replaced(attempt, job)


def attempt_superseded(job_id: uuid.UUID, attempt_number: int) -> bool:
    """Whether a launch has superseded this attempt by now. It does so under the job's
    lock, so the answer stands for a caller that holds it."""
    superseded: bool = HostedHarnessAttempt.no_workspace_objects.filter(
        job_id=job_id,
        attempt_number=attempt_number,
        state=HostedHarnessAttempt.State.SUPERSEDED,
    ).exists()
    return superseded


def publication_refused(attempt: HostedHarnessAttempt, job: HostedHarnessJob) -> bool:
    """attempt_displaced, for a caller that has ``job`` locked to publish to it what
    ``attempt`` found. The attempt is as a poll read it earlier, so whether a launch
    superseded it since is read again."""
    return attempt_displaced(attempt, job) or attempt_superseded(
        job.pk, attempt.attempt_number
    )


def later_launch_pending(job_id: uuid.UUID, slot_id: str | None) -> bool:
    """Whether the job has a launch that came after the one admitted with ``slot_id``,
    and that has no attempt yet: it waits for capacity, is under way, or has its sandbox
    already. The caller has the job locked, as a launch that takes a slot or registers
    does. A launch that had no slot cannot tell, and has none after it.

    A job has one pending slot at most, and a launch takes a new one only when there is
    none, so another pending slot is a later launch's: no clocks are compared. A slot
    turns active ahead of its launch's attempt, and an active one can also be what an
    earlier launch left behind, so it counts only when it was made after this launch's.
    One that activate_slot made in the place of a slot whose lease ran out is not a
    launch of its own: it is of the launch admitted last ahead of it."""
    from simulate.models import SandboxSlot

    if not slot_id:
        return False
    pending = (SandboxSlot.State.WAITING, SandboxSlot.State.ACQUIRING)
    registered = HostedHarnessAttempt.no_workspace_objects.filter(
        provider_ref=OuterRef("provider_ref")
    )
    # Read at once: a slot turns active without the job's lock.
    slots = (
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(job_id)
        )
        .annotate(has_attempt=Exists(registered))
        .order_by("created_at")
        .values(
            "id",
            "state",
            "provider_ref",
            "enqueued_at",
            "acquired_at",
            "lease_expires_at",
            "has_attempt",
        )
    )
    now = timezone.now()
    past_own = admitted_since = False
    for slot in slots:
        if str(slot["id"]) == str(slot_id):
            past_own = True
            continue
        if slot["state"] in pending:
            return True
        if not past_own:
            continue
        # Only a slot made active outright was queued and acquired at one time.
        in_place = slot["provider_ref"] and slot["acquired_at"] == slot["enqueued_at"]
        admitted_since = admitted_since or not in_place
        expires_at = slot["lease_expires_at"]
        if (
            admitted_since
            and slot["state"] == SandboxSlot.State.ACTIVE
            and not slot["has_attempt"]
            and (expires_at is None or expires_at > now)
        ):
            return True
    return False


def browser_slot_refused(
    job: HostedHarnessJob,
    *,
    attempt: HostedHarnessAttempt | None = None,
    launch: CertifyLaunch | None = None,
    slot_id: str | None = None,
) -> bool:
    """Whether the browser slot of ``job``, which the caller has locked, is a later
    launch's by now, so that neither ``attempt`` nor the ``launch`` that ended without
    one, admitted with ``slot_id``, releases it. The slot is held by job and names no
    launch. An ended job has no launch that goes on, so its slot is always released."""
    if job.deleted or job.state in _TERMINAL_STATES:
        return False
    if attempt is not None:
        if publication_refused(attempt, job):
            return True
        if not slot_id and attempt.provider_ref:
            slot_id = _slot_of_sandbox(job, attempt.provider_ref)
        elif not slot_id and _launch_admitted(job.pk):
            return True
    if launch is not None:
        if launch_cycle(job) != launch.cycle:
            return True
        if job.current_attempt_number != launch.attempt_number:
            # The attempt that moved the job on can be the launch's own.
            current = HostedHarnessAttempt.no_workspace_objects.filter(
                job_id=job.pk, attempt_number=job.current_attempt_number
            )
            if current.values_list("id", flat=True).first() != launch.attempt_id:
                return True
    return later_launch_pending(job.pk, slot_id)


def _launch_admitted(job_id: uuid.UUID) -> bool:
    """Whether a launch of the job waits for capacity, is under way, or has a sandbox
    and no attempt for it yet. This is asked for an attempt that got no sandbox and
    whose slot is not known: its own launch is over, so any such launch is a later one.
    The caller has the job locked."""
    from simulate.models import SandboxSlot

    registered = HostedHarnessAttempt.no_workspace_objects.filter(
        provider_ref=OuterRef("provider_ref")
    )
    pending = Q(state__in=(SandboxSlot.State.WAITING, SandboxSlot.State.ACQUIRING))
    leased = Q(lease_expires_at__isnull=True) | Q(lease_expires_at__gt=timezone.now())
    has_sandbox = Q(state=SandboxSlot.State.ACTIVE, has_attempt=False) & leased
    admitted: bool = (
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB, owner_id=str(job_id)
        )
        .annotate(has_attempt=Exists(registered))
        .filter(pending | has_sandbox)
        .exists()
    )
    return admitted


def _slot_of_sandbox(job: HostedHarnessJob, provider_ref: str) -> str | None:
    """The slot, released or not, that ``job`` had for the sandbox."""
    from simulate.models import SandboxSlot

    slot_id = (
        SandboxSlot.no_workspace_objects.filter(
            kind=SandboxSlot.Kind.HOSTED_JOB,
            owner_id=str(job.pk),
            provider_ref=provider_ref,
        )
        .order_by("created_at")
        .values_list("id", flat=True)
        .last()
    )
    return None if slot_id is None else str(slot_id)


def launch_failure_refused(attempt_id: uuid.UUID, slot_id: str | None) -> bool:
    """Whether the job has moved past the attempt whose launch failed, or a later launch
    than that one, which had ``slot_id``, is about to supersede it: the failure is then
    neither the attempt's ending nor the job's. It is decided under the attempt's lock
    and its job's, which the caller's transaction keeps, and the attempt is superseded
    here if that launch has not yet. An attempt whose guest was started is handed back
    to a later launch, not superseded, and a Stop leaves none to follow, so either
    failure is recorded."""
    attempt = (
        HostedHarnessAttempt.no_workspace_objects.select_for_update()
        .select_related("job")
        .get(id=attempt_id)
    )
    job = attempt.job
    displaced = attempt_displaced(attempt, job)
    if not displaced and (
        job.cancel_requested_at is not None
        or attempt.state not in _UNFINISHED_ATTEMPT_STATES
        or attempt_already_launched(job, attempt) is not None
        or not later_launch_pending(job.id, slot_id)
    ):
        return False
    # One that had ended by itself, ahead of a rerun, keeps that ending.
    ended = displaced and bool(attempt.terminal_stage)
    if attempt.state in _UNFINISHED_ATTEMPT_STATES and not ended:
        attempt.state = HostedHarnessAttempt.State.SUPERSEDED
        attempt.save(update_fields=["state", "updated_at"])
    return True


def lock_environment_of(job: HostedHarnessJob) -> None:
    """Lock the environment ``job`` belongs to, ahead of the job itself: a move of the
    environment's defaults, or a new validation of it, holds this lock while it writes
    the bundles, versions and scenarios that a launch or poll of the job writes too, and
    either may then wait for the job. An environment's own build has none."""
    if job.environment_id is not None:
        HostedHarnessJob.no_workspace_objects.select_for_update().filter(
            id=job.environment_id
        ).first()


def revoke_prior_attempt_credentials(locked_job: HostedHarnessJob) -> None:
    """Close prior attempts of a job the caller holds locked."""
    number = locked_job.current_attempt_number
    HostedHarnessJob.no_workspace_objects.filter(pk=locked_job.pk).update(
        credentials_revoked_through=Greatest(
            F("credentials_revoked_through"), Value(number)
        )
    )
    locked_job.credentials_revoked_through = max(
        locked_job.credentials_revoked_through, number
    )


def rerun_calls_in_run(
    test_execution: TestExecution, call_execution_ids: list[uuid.UUID]
) -> HostedHarnessJob:
    """Re-run chosen calls of a finished Run as a new attempt of that same Run.

    Each call row is reset in place and refilled by the new attempt's receipt. The
    earlier result survives as a ``CallExecutionSnapshot`` and in the earlier attempt's
    ``receipt_history``; nothing about it is deleted.
    """
    from simulate.services.alk_simulate_ingestion import (
        PREALLOCATED_CALL_METADATA_KEYS,
    )
    from simulate.services.call_rerun import clear_calls_for_rerun
    from simulate.services.harness_agent_versions import (
        _side_row,
        lent_side_row,
        values_gate,
    )
    from simulate.services.harness_versioning.backfill import effective_runtime
    from simulate.services.hosted_harness_ingress import public_base_url
    from simulate.temporal.client import hosted_harness_gateway_workflow_running

    base_url = public_base_url(error_status=503)
    if not call_execution_ids:
        raise HostedHarnessError(
            "call_selection_empty", "select at least one call", status_code=400
        )
    saved = (
        HostedHarnessJob.no_workspace_objects.filter(
            test_execution_id=test_execution.id
        )
        .values_list("id", "payload")
        .first()
    )
    if saved is None:
        raise HostedHarnessError(
            "run_not_rerunnable",
            "this run has no saved harness job to re-run",
            status_code=409,
        )
    job_id, saved_payload = saved
    if HostedHarnessJob.no_workspace_objects.filter(
        id=job_id, payload__metadata__has_key="policy_endpoint"
    ).exists():
        # An outside trainer's run (RL path B): its model is the trainer's, whose key is
        # deleted once the run ends, and its episodes are the trainer's to read as they were.
        raise HostedHarnessError(
            "run_not_rerunnable",
            "this run's agent called an outside trainer's model; start a new run instead",
            status_code=409,
        )
    # Paused platform telephony refuses the re-run before any call row is reset, with
    # `auto` resolved from the credential names as the launch resolves it.
    _refuse_if_saved_telephony_paused(saved_payload or {})
    # The job and run turn terminal before the previous gateway workflow returns, and
    # starting its id again while it is still exiting would attach to it, not launch.
    try:
        workflow_running = hosted_harness_gateway_workflow_running(str(job_id))
    except Exception as exc:
        raise HostedHarnessError(
            "scheduler_unavailable",
            "Hosted rerun could not be scheduled",
            status_code=503,
            retryable=True,
        ) from exc
    if workflow_running:
        raise HostedHarnessError(
            "rerun_in_progress",
            "this run is still running or grading; re-run its calls once it finishes",
            status_code=409,
        )
    pinned = HostedHarnessJob.no_workspace_objects.filter(
        id=job_id,
        environment_version_id__isnull=False,
        agent_version_id__isnull=False,
    ).first()
    if pinned is not None:
        # The re-run keeps its run's versions, so this needs no lock. A row a build
        # recorded is none unless the run's environment is the build made from it.
        environment = pinned.environment if pinned.environment_id else pinned
        runtime = lent_side_row(environment, _side_row(pinned.agent_version_id))
        values_gate(effective_runtime(pinned, runtime))
    with transaction.atomic():
        from simulate.services.harness_usage import (
            admit_harness_call_run,
            is_cloud_billing_active,
            lock_org_usage_admission,
        )

        lock_org_usage_admission(str(test_execution.run_test.organization_id))
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related("environment")
            .get(id=job_id)
        )
        execution = TestExecution.no_workspace_objects.select_for_update().get(
            id=test_execution.id
        )
        # The job and the run settle separately: transport ends with the job, grading
        # with the run. A re-run waits for both so it never races either one.
        if job.state not in _TERMINAL_STATES or execution.status not in (
            TestExecution.ExecutionStatus.COMPLETED,
            TestExecution.ExecutionStatus.FAILED,
            TestExecution.ExecutionStatus.CANCELLED,
        ):
            raise HostedHarnessError(
                "rerun_in_progress",
                "this run is still running or grading; re-run its calls once it finishes",
                status_code=409,
            )
        admit_harness_call_run(
            job.environment or job,
            as_harness_error=True,
            exclude_job_id=job.id,
            lock_already_held=True,
        )
        from simulate.services.credit_cap_migration import job_dollar_cap

        # An in-run rerun of chosen calls at or over the limit is refused.
        run_cap = job_dollar_cap(job)
        if run_cap is not None and is_cloud_billing_active():
            if job.limit_reached_at is not None:
                raise HostedHarnessError(
                    "run_limit_reached",
                    "This run reached its credit limit. Raise the limit to continue.",
                    status_code=409,
                )
            spent_credits = _current_run_spent_credits(job)
            if spent_credits >= run_cap:
                raise HostedHarnessError(
                    "run_limit_reached",
                    "This run reached its credit limit. Raise the limit to continue.",
                    status_code=409,
                )
        allocations = list(
            HostedHarnessExecution.no_workspace_objects.filter(
                job=job, call_execution_id__in=call_execution_ids
            ).select_related("call_execution")
        )
        if len(allocations) != len(set(call_execution_ids)):
            raise HostedHarnessError(
                "call_selection_unknown",
                "some selected calls do not belong to this run",
                status_code=400,
            )
        clear_calls_for_rerun(
            [allocation.call_execution for allocation in allocations],
            keep_metadata_keys=PREALLOCATED_CALL_METADATA_KEYS,
        )
        payload = dict(job.payload)
        next_metadata = {
            **(payload.get("metadata") or {}),
            RERUN_EXECUTION_KEYS: sorted(
                allocation.execution_key for allocation in allocations
            ),
            # The re-run gets the infrastructure retry budget of a new Run.
            **next_run_cycle(job),
        }
        next_metadata.pop("usage_limit", None)
        next_metadata.pop("capacity_wait_from", None)
        payload["metadata"] = next_metadata
        ensure_live_stop_record(job)
        job.payload = payload
        # A retry starts a new attempt: a lapse left by the old one must not hand it a place.
        from simulate.services.sandbox_admission import (
            fence_lapsed_hosted_job_slots,
        )

        fence_lapsed_hosted_job_slots(job.id)
        job.state = HostedHarnessJob.State.QUEUED
        job.current_stage = "queued"
        job.failure = None
        job.terminal_at = None
        job.cancel_requested_at = None
        job.cancel_reason = None
        job.cancel_confirmed_at = None
        job.cancel_confirmed_by = ""
        job.cost_final_at = None
        job.final_usd = None
        job.cost_adjusted_at = None
        revoke_prior_attempt_credentials(job)
        job.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "cancel_requested_at",
                "cancel_reason",
                "cancel_confirmed_at",
                "cancel_confirmed_by",
                "cost_final_at",
                "final_usd",
                "cost_adjusted_at",
                "updated_at",
            ]
        )
        if job.assembled_bundle_id is not None:
            from simulate.services.harness_versioning.assembly import (
                reset_failed_bundle_id,
            )

            # An explicit rerun clears a prior certification failure so this run can certify again.
            reset_failed_bundle_id(job.assembled_bundle_id)
        execution.status = TestExecution.ExecutionStatus.RUNNING
        execution.completed_at = None
        execution.error_reason = None
        # The hosted harness records the rerun calls' results.
        execution.execution_metadata = with_result_sink(
            execution.execution_metadata, HOSTED_HARNESS_RESULT_SINK
        )
        execution.save(
            update_fields=[
                "status",
                "completed_at",
                "error_reason",
                "execution_metadata",
                "updated_at",
            ]
        )
        update_execution_counts(job)
        from simulate.selectors.live_run import invalidate_live_run_snapshot

        invalidate_live_run_snapshot(job.test_execution_id)

    _launch_hosted_rerun_workflow(job, base_url)
    return job


def _current_run_spent_credits(job: HostedHarnessJob) -> float:
    """Derive current list-rate credits spent on a hosted job inside a savepoint."""
    from decimal import Decimal

    from simulate.services.harness_usage import credits_of, provisional_sim_usd

    try:
        with transaction.atomic():
            sim_usd, _ = provisional_sim_usd(job)
            eval_usd = (job.fix_eval_cost_usd or Decimal(0)).quantize(Decimal("0.0001"))
            return credits_of(sim_usd + eval_usd)
    except Exception as exc:
        logger.exception("hosted_run_credit_spend_check_failed", job_id=str(job.id))
        raise HostedHarnessError(
            "usage_check_failed",
            "Unable to verify run credit spend right now.",
            status_code=422,
        ) from exc


def _launch_hosted_rerun_workflow(job: HostedHarnessJob, base_url: str) -> None:
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    retry_cfg = job.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(job.id),
            base_url,
            retry_cfg["max_infrastructure_attempts"],
            retry_cfg["initial_backoff_seconds"],
            retry_cfg["max_backoff_seconds"],
        )
    except Exception as exc:
        with transaction.atomic():
            locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job.id
            )
            now = timezone.now()
            locked.state = HostedHarnessJob.State.FAILED
            locked.current_stage = "failed"
            locked.terminal_at = now
            locked.failure = {
                "domain": "infrastructure",
                "stage": "queued",
                "code": "scheduler_unavailable",
                "message": "Hosted rerun could not be scheduled",
            }
            locked.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "terminal_at",
                    "failure",
                    "updated_at",
                ]
            )
            schedule_job_sandbox_key_retirement(locked.id)
            project_terminal_job_onto_run(locked, now)
        raise HostedHarnessError(
            "scheduler_unavailable",
            "Hosted rerun could not be scheduled",
            status_code=503,
            retryable=True,
        ) from exc


def resume_run(
    test_execution: TestExecution,
    *,
    user: Any,
    max_credits: Decimal | int | None = None,
) -> list[uuid.UUID]:
    """Run again only the calls an interrupted Run did not finish, as a new attempt of that
    same Run on its pinned versions, and return those calls. Finished calls keep their
    results and are neither run nor charged again. Versions are only ever soft-deleted, so
    a pin stays set and its ``deleted`` flag says whether that version is gone.

    When ``max_credits`` is provided (raise and continue), validates it above derived
    provisional spend and at or below the workspace policy, raises the job's limit, clears
    the refusal and finalization timestamps, and queues only the unfinished calls in one
    atomic transaction before starting the gateway workflow.
    """
    from simulate.selectors.run_resume import (
        RESUMES,
        ResumeRefused,
        check_resume,
        job_stopped_by_usage_limit,
        resumable_job,
    )
    from simulate.services.alk_simulate_ingestion import (
        PREALLOCATED_CALL_METADATA_KEYS,
    )
    from simulate.services.call_rerun import clear_calls_for_rerun
    from simulate.services.credit_cap_migration import job_dollar_cap
    from simulate.services.harness_agent_versions import (
        _side_row,
        lent_side_row,
        values_gate,
    )
    from simulate.services.harness_usage import (
        is_cloud_billing_active,
        resolve_run_limit,
    )
    from simulate.services.harness_versioning.backfill import effective_runtime
    from simulate.services.hosted_harness_ingress import public_base_url
    from simulate.temporal.client import hosted_harness_gateway_workflow_running

    # Fast-fail before checking the scheduler if no resumable job exists.
    initial_job = resumable_job(test_execution)
    if initial_job is None:
        check = check_resume(test_execution, None)
        if isinstance(check, ResumeRefused):
            raise HostedHarnessError(check.code, check.message, status_code=409)
        raise HostedHarnessError(
            "run_not_resumable", "this run cannot be resumed", status_code=409
        )

    _refuse_if_saved_telephony_paused(initial_job.payload or {})
    base_url = public_base_url(error_status=503)
    try:
        workflow_running = hosted_harness_gateway_workflow_running(str(initial_job.id))
    except Exception as exc:
        raise HostedHarnessError(
            "scheduler_unavailable",
            "Hosted rerun could not be scheduled",
            status_code=503,
            retryable=True,
        ) from exc
    if workflow_running:
        raise HostedHarnessError(
            "rerun_in_progress",
            "this run is still running or grading; resume it once it finishes",
            status_code=409,
        )
    if (
        initial_job.environment_version_id is not None
        and initial_job.agent_version_id is not None
    ):
        environment = (
            initial_job.environment if initial_job.environment_id else initial_job
        )
        runtime = lent_side_row(environment, _side_row(initial_job.agent_version_id))
        values_gate(effective_runtime(initial_job, runtime))

    with transaction.atomic():
        from simulate.services.harness_usage import (
            admit_harness_call_run,
            lock_org_usage_admission,
        )

        lock_org_usage_admission(str(initial_job.organization_id))
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update(of=("self",))
            .select_related(
                "environment",
                "agent_version",
                "environment_version",
                "suite_version",
                "assembled_bundle",
            )
            .get(id=initial_job.id)
        )
        execution = TestExecution.no_workspace_objects.select_for_update().get(
            id=test_execution.id
        )
        check = check_resume(execution, job)
        if isinstance(check, ResumeRefused):
            raise HostedHarnessError(check.code, check.message, status_code=409)
        admit_harness_call_run(
            job.environment or job,
            as_harness_error=True,
            exclude_job_id=job.id,
            lock_already_held=True,
        )

        # A resume runs on the versions the run used, never on others.
        gone = [
            label
            for label, pin in (
                ("agent version", job.agent_version),
                ("environment version", job.environment_version),
                ("scenario suite version", job.suite_version),
                ("assembled bundle", job.assembled_bundle),
            )
            if pin is not None and getattr(pin, "deleted", False)
        ]
        if gone:
            raise HostedHarnessError(
                "resume_version_missing",
                f"this run used a {', '.join(gone)} that is no longer available",
                status_code=409,
            )

        stopped_by = job_stopped_by_usage_limit(job)
        if max_credits is not None:
            if not is_cloud_billing_active():
                raise HostedHarnessError(
                    "run_limit_unavailable",
                    "Run credit limits are only available with cloud billing.",
                    status_code=422,
                )
            spent_credits = _current_run_spent_credits(job)
            if max_credits <= spent_credits:
                raise HostedHarnessError(
                    "run_limit_too_low",
                    f"Raise the limit above the {spent_credits:g} credits already used.",
                    status_code=422,
                    details={"current_usage": spent_credits},
                )
            resolved_limit = resolve_run_limit(
                job.workspace_id,
                max_credits,
                apply_policy=True,
                voice=_resolve_scenario_modality(job, {}) == "voice",
            )
            # A legacy $0.01-credit limit resolves below what was sent; the limit
            # it resolves to must still be above the spend.
            if resolved_limit is not None and resolved_limit <= spent_credits:
                raise HostedHarnessError(
                    "run_limit_too_low",
                    f"Raise the limit above the {spent_credits:g} credits already used.",
                    status_code=422,
                    details={"current_usage": spent_credits},
                )
            job.max_credits = resolved_limit
            # The raised limit is in $1.00 credits; mark it so the cap migrator
            # never rescales it as a legacy $0.01 value.
            job.credit_unit_migrated = True
            job.limit_reached_at = None
        else:
            if stopped_by == "run_limit":
                raise HostedHarnessError(
                    "run_limit_reached",
                    "Raise the limit to continue.",
                    status_code=409,
                )
            run_cap = job_dollar_cap(job)
            if run_cap is not None and is_cloud_billing_active():
                spent_credits = _current_run_spent_credits(job)
                if spent_credits >= run_cap:
                    raise HostedHarnessError(
                        "run_limit_reached",
                        "Raise the limit to continue.",
                        status_code=409,
                    )

        call_ids = [item.call_execution_id for item in check.unfinished]
        allocations = list(
            HostedHarnessExecution.no_workspace_objects.filter(
                job=job, call_execution_id__in=call_ids
            ).select_related("call_execution")
        )
        clear_calls_for_rerun(
            [allocation.call_execution for allocation in allocations],
            keep_metadata_keys=PREALLOCATED_CALL_METADATA_KEYS,
        )

        payload = dict(job.payload)
        next_metadata = {
            **(payload.get("metadata") or {}),
            RERUN_EXECUTION_KEYS: sorted(
                allocation.execution_key for allocation in allocations
            ),
            **next_run_cycle(job),
        }
        next_metadata.pop("usage_limit", None)
        next_metadata.pop("capacity_wait_from", None)
        payload["metadata"] = next_metadata
        ensure_live_stop_record(job)
        job.payload = payload
        # A retry starts a new attempt: a lapse left by the old one must not hand it a place.
        from simulate.services.sandbox_admission import (
            fence_lapsed_hosted_job_slots,
        )

        fence_lapsed_hosted_job_slots(job.id)
        job.state = HostedHarnessJob.State.QUEUED
        job.current_stage = "queued"
        job.failure = None
        job.terminal_at = None
        job.cancel_requested_at = None
        job.cancel_reason = None
        job.cancel_confirmed_at = None
        job.cancel_confirmed_by = ""
        job.cost_final_at = None
        job.final_usd = None
        job.cost_adjusted_at = None
        revoke_prior_attempt_credentials(job)
        job.save(
            update_fields=[
                "payload",
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "cancel_requested_at",
                "cancel_reason",
                "cancel_confirmed_at",
                "cancel_confirmed_by",
                "max_credits",
                "credit_unit_migrated",
                "limit_reached_at",
                "cost_final_at",
                "final_usd",
                "cost_adjusted_at",
                "updated_at",
            ]
        )
        if job.assembled_bundle_id is not None:
            from simulate.services.harness_versioning.assembly import (
                reset_failed_bundle_id,
            )

            # Resuming a failed run clears a prior certification failure so it can certify again.
            reset_failed_bundle_id(job.assembled_bundle_id)

        exec_metadata = dict(execution.execution_metadata or {})
        exec_metadata[RESUMES] = [
            *(exec_metadata.get(RESUMES) or []),
            {
                "at": timezone.now().isoformat(),
                "by": str(user.id) if user is not None else None,
                "calls": len(call_ids),
            },
        ]
        execution.status = TestExecution.ExecutionStatus.RUNNING
        execution.completed_at = None
        execution.error_reason = None
        # The hosted harness records the resumed calls' results.
        execution.execution_metadata = with_result_sink(
            exec_metadata, HOSTED_HARNESS_RESULT_SINK
        )
        execution.save(
            update_fields=[
                "status",
                "completed_at",
                "error_reason",
                "execution_metadata",
                "updated_at",
            ]
        )
        update_execution_counts(job)
        from simulate.selectors.live_run import invalidate_live_run_snapshot

        invalidate_live_run_snapshot(job.test_execution_id)

    _launch_hosted_rerun_workflow(job, base_url)
    logger.info("hosted_run_resumed", job=str(job.id), calls=len(call_ids))
    return call_ids


def executions_without_result(
    job: HostedHarnessJob,
    attempt_number: int,
    *,
    platform_receipts_settle: bool = False,
) -> list[str] | None:
    """The keys of the executions an attempt was sent and delivered no result for.

    None when it was sent none: a build's product is its bundle, not call results. A
    result an earlier attempt delivered is not this attempt's. A receipt the platform's
    own failure ended is no result either: the call was interrupted, and its receipt
    is not charged, so running it again charges it once.

    A Stop on a completed attempt reruns nothing, so with ``platform_receipts_settle``
    the platform's own result_not_received receipt counts as the call's outcome:
    nothing more will arrive for it.
    """
    if job.environment_id is None:
        return None
    executions = HostedHarnessExecution.no_workspace_objects.filter(job=job)
    rerun_keys = (job.payload.get("metadata") or {}).get(RERUN_EXECUTION_KEYS)
    if rerun_keys:
        executions = executions.filter(execution_key__in=rerun_keys)
    if not executions.exists():
        return None
    receipts = HostedHarnessReceipt.no_workspace_objects.filter(
        job=job, attempt_number=attempt_number, execution__isnull=False
    )
    interrupted = receipts.filter(
        body__failure__domain__in=sorted(PLATFORM_FAILURE_DOMAINS)
    )
    if platform_receipts_settle:
        interrupted = interrupted.exclude(body__failure__code="result_not_received")
    interrupted_ids = interrupted.values("id")
    received = receipts.exclude(id__in=interrupted_ids).values("execution_id")
    return sorted(
        executions.exclude(id__in=received).values_list("execution_key", flat=True)
    )


def keep_delivered_attempt(attempt: HostedHarnessAttempt) -> bool:
    """Keep the Run of an attempt whose every call delivered its result, whatever ended the
    guest, and say whether it did. The caller has checked that no result is missing.

    When the guest's terminal event was lost, the platform records its own ending, as it does
    for a cancel: a reason no guest sends, and terminal_event_received stays False. A completed
    ending the guest sent stands, and manifest_acked stays False as the record of a manifest
    that never arrived. An ending the guest reported as failed or canceled is its own, and a
    cancellation stays one.

    A failure the platform recorded earlier (an unreachable sandbox whose delete was still in
    progress, before the last result landed) does not describe the Run kept here, so it is
    cleared. When that failure replaced a completed ending the guest sent, the guest's
    ending is restored.
    """
    if attempt.terminal_stage == "canceled":
        return False
    if attempt.terminal_event_received:
        if attempt.terminal_stage != "completed" and not _replaced_guest_completion(
            attempt
        ):
            return False
        attempt.terminal_stage = "completed"
        logger.warning(
            "hosted_run_kept_with_every_result_in",
            attempt_id=str(attempt.id),
            provider_ref=str(attempt.provider_ref),
        )
    elif attempt.terminal_reason != "terminal_event_lost":
        # An earlier poll that recorded this ending already logged it.
        attempt.terminal_stage = "completed"
        attempt.terminal_reason = "terminal_event_lost"
        logger.warning(
            "hosted_run_completed_by_platform",
            job_id=str(attempt.job_id),
            attempt_id=str(attempt.id),
            reason="terminal_event_lost",
        )
    attempt.terminal_failure = None
    attempt.failure_attribution = None
    attempt.failure_signature = None
    attempt.incident_ref = None
    attempt.save(
        update_fields=[
            "terminal_stage",
            "terminal_reason",
            "terminal_failure",
            "failure_attribution",
            "failure_signature",
            "incident_ref",
            "updated_at",
        ]
    )
    return True


def fail_unscheduled_run(
    run: HostedHarnessJob,
    message: str = "Selected harness Run could not be scheduled",
    *,
    code: str = "scheduler_unavailable",
) -> bool:
    """Fail a Run whose workflow could not be started, and say whether it was still queued;
    its execution records the same reason."""
    with transaction.atomic():
        now = fail_unscheduled(run, message, code=code)
        if now is not None and run.test_execution_id:
            TestExecution.no_workspace_objects.filter(id=run.test_execution_id).update(
                status=TestExecution.ExecutionStatus.FAILED,
                completed_at=now,
                error_reason=message,
            )
            from simulate.selectors.live_run import invalidate_live_run_snapshot

            invalidate_live_run_snapshot(run.test_execution_id)
            if run.fix_run_id is None and run.verify_of_id is None:
                schedule_environment_update(
                    organization_id=run.organization_id,
                    workspace_id=run.workspace_id,
                    resource=EnvironmentUpdateResource.SIMULATION_RUN,
                    environment_id=run.environment_id or run.id,
                    run_test_id=run.run_test_id,
                    test_execution_id=run.test_execution_id,
                    state=TestExecution.ExecutionStatus.FAILED,
                )
    return now is not None


def requeue_unscheduled_run(
    run: HostedHarnessJob, *, metadata: Mapping[str, Any] | None = None
) -> HostedHarnessJob | None:
    """Put a Run the scheduler never took back in the queue, so a repeat of its request can
    dispatch it again. ``metadata`` is merged into its payload's metadata. Returns the
    requeued Run, or None when ``run`` is anything but a ``scheduler_unavailable`` failure."""
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=run.id
        )
        if (
            locked.state != HostedHarnessJob.State.FAILED
            or (locked.failure or {}).get("code") != "scheduler_unavailable"
        ):
            return None
        revoke_prior_attempt_credentials(locked)
        now = timezone.now()
        # A retry starts a new attempt: a lapse left by the old one must not hand it a place.
        from simulate.services.sandbox_admission import (
            fence_lapsed_hosted_job_slots,
        )

        fence_lapsed_hosted_job_slots(locked.id)
        locked.state = HostedHarnessJob.State.QUEUED
        locked.current_stage = "queued"
        locked.completed_count = 0
        locked.failed_count = 0
        locked.uploaded_artifact_bytes = 0
        locked.terminal_at = None
        locked.failure = None
        locked.content_updated_at = now
        update_fields = [
            "state",
            "current_stage",
            "completed_count",
            "failed_count",
            "uploaded_artifact_bytes",
            "terminal_at",
            "failure",
            "content_updated_at",
            "updated_at",
        ]
        if metadata:
            payload = dict(locked.payload or {})
            payload["metadata"] = {**(payload.get("metadata") or {}), **metadata}
            locked.payload = payload
            update_fields.append("payload")
        locked.save(update_fields=update_fields)
        if locked.test_execution_id is not None:
            TestExecution.no_workspace_objects.filter(
                id=locked.test_execution_id
            ).update(
                status=TestExecution.ExecutionStatus.PENDING,
                started_at=now,
                completed_at=None,
                completed_calls=0,
                failed_calls=0,
                error_reason=None,
            )
    return locked


# The failures the platform records when it loses an attempt: the sandbox went away or
# stopped answering, the guest crashed, or its ending or manifest never arrived. None of
# them describes a Run whose every call delivered its result.
PLATFORM_LOSS_CODES = frozenset(
    {
        "sandbox_disappeared",
        "sandbox_unreachable",
        "guest_crashed",
        "evidence_undeliverable",
        "terminal_delivery_incomplete",
    }
)


def fail_lost_attempt(attempt: HostedHarnessAttempt, failure: dict[str, Any]) -> None:
    """Put the platform's failure for a lost attempt on ``attempt``; the caller saves it.

    A completed ending the guest already sent is remembered in the failure, so that if
    the missing results land after all, keep_delivered_attempt gives the guest its
    ending back instead of leaving a finished Run failed. A loss recorded over an earlier
    one that remembers it keeps remembering it, as when the sandbox is still unreachable
    on the next poll while its delete is in progress.
    """
    if (
        attempt.terminal_event_received and attempt.terminal_stage == "completed"
    ) or _replaced_guest_completion(attempt):
        failure = {
            **failure,
            "details": {**(failure.get("details") or {}), "guest_stage": "completed"},
        }
    attempt.terminal_stage = "failed"
    attempt.terminal_failure = failure
    attempt.state = HostedHarnessAttempt.State.FAILED


def _replaced_guest_completion(attempt: HostedHarnessAttempt) -> bool:
    failure = attempt.terminal_failure
    return (
        isinstance(failure, dict)
        and failure.get("code") in PLATFORM_LOSS_CODES
        and (failure.get("details") or {}).get("guest_stage") == "completed"
    )


def _lost_by_platform(attempt: HostedHarnessAttempt) -> bool:
    failure = attempt.terminal_failure
    return (
        isinstance(failure, dict)
        and failure.get("code") in PLATFORM_LOSS_CODES
        and platform_set_failure(attempt) is None
    )


def execution_manifest_for_job(job: HostedHarnessJob) -> list[dict[str, Any]]:
    """Build the per-trial execution manifest from ``HostedHarnessExecution`` rows.

    Falls back to legacy ``payload.metadata.execution_manifest`` when no execution
    rows exist for the job.
    """
    rows = list(
        HostedHarnessExecution.no_workspace_objects.filter(job_id=job.id)
        .select_related("source_scenario")
        .order_by("created_at", "execution_key")
    )
    if rows:
        return [
            {
                "execution_key": row.execution_key,
                "scenario_key": row.source_scenario.scenario_key,
                "scenario_id": str(row.source_scenario.scenario_id),
                "dataset_row_id": (
                    str(row.source_scenario.dataset_row_id)
                    if row.source_scenario.dataset_row_id
                    else None
                ),
                "trial_index": row.trial_index,
                "call_execution_id": str(row.call_execution_id),
            }
            for row in rows
        ]
    metadata = (getattr(job, "payload", None) or {}).get("metadata") or {}
    manifest = metadata.get("execution_manifest")
    return list(manifest) if isinstance(manifest, list) else []


def scope_dispatch_to_rerun(dispatch_payload: dict[str, Any]) -> dict[str, Any]:
    """Narrow a Run's dispatch document to the executions an in-run re-run chose."""

    metadata = dict(dispatch_payload.get("metadata") or {})
    chosen = set(metadata.pop(RERUN_EXECUTION_KEYS, None) or ())
    if not chosen:
        return dispatch_payload
    raw_manifest = metadata.get("execution_manifest")
    if not isinstance(raw_manifest, list):
        return {**dispatch_payload, "scenario_count": len(chosen), "metadata": metadata}
    manifest = [entry for entry in raw_manifest if entry["execution_key"] in chosen]
    metadata["execution_manifest"] = manifest
    return {**dispatch_payload, "scenario_count": len(manifest), "metadata": metadata}


def scope_dispatch_to_registered(
    dispatch_payload: dict[str, Any], job: HostedHarnessJob
) -> dict[str, Any]:
    """Narrow a dispatch document built before its attempt registered to the executions
    the job chose at registration, where a retry drops the calls whose results landed
    after cleanup."""
    chosen = (job.payload.get("metadata") or {}).get(RERUN_EXECUTION_KEYS)
    if not chosen:
        return dispatch_payload
    metadata = {
        **(dispatch_payload.get("metadata") or {}),
        RERUN_EXECUTION_KEYS: chosen,
    }
    return scope_dispatch_to_rerun({**dispatch_payload, "metadata": metadata})


def _apply_parallelism_admission(
    job: HostedHarnessJob, snapshot_digest: str | None
) -> int:
    """Decide + record the W>1 admission under the shared guard; return admitted W.

    Reads the requested parallelism from ``job.payload.runtime.parallelism`` (the
    immutable stored intent) and, when the shared guard denies W>1, records
    ``metadata.parallelism_clamped = {"requested": N}`` so support and the FE can
    see it. When the request is admitted (W<=1, or W>1 that qualifies), any stale
    clamp marker from a prior attempt is cleared so a rerun that now qualifies
    drops the notice. The requested value itself is never rewritten.

    Returns the ADMITTED parallelism so ``register_attempt`` can surface it as the
    single admission source of truth — the gateway applies this returned value to
    the ephemeral guest job.json rather than independently re-running the guard.
    """
    runtime = job.payload.get("runtime") or {}
    requested = runtime.get("parallelism") or 1
    # The marker describes the Run's admission. An in-run re-run or a relaunch of lost
    # calls runs fewer of the Run's calls, and running fewer calls is no clamp.
    admitted, reason = admission(job.payload, snapshot_digest)
    clamped = admitted != requested
    metadata = dict(job.payload.get("metadata") or {})
    changed = False
    if clamped:
        marker = {"requested": requested, "admitted": admitted}
        # The submit-time belt and a run's copy of its environment's metadata can already
        # carry this marker, so a job's first attempt alerts even when the marker is not new.
        new_marker = metadata.get("parallelism_clamped") != marker
        if new_marker:
            metadata["parallelism_clamped"] = marker
            changed = True
        alert = new_marker or not job.current_attempt_number
        if alert and requested > 1 and admitted == 1 and reason:
            # Error level so the deployed Sentry integration raises one issue (grouped by
            # event, with a count) instead of a breadcrumb; sent only once the attempt is
            # committed, never for one that is refused and rolled back.
            transaction.on_commit(
                partial(
                    logger.error,
                    "harness_parallelism_clamped",
                    job_id=str(job.id),
                    requested=requested,
                    admitted=admitted,
                    reason=reason,
                )
            )
    elif "parallelism_clamped" in metadata:
        metadata.pop("parallelism_clamped")
        changed = True
    if changed:
        payload = dict(job.payload)
        payload["metadata"] = metadata
        job.payload = payload
        job.save(update_fields=["payload", "updated_at"])
    # An in-run re-run executes only its chosen calls, so W is bounded by those.
    from simulate.services.harness_capacity import configured_capacity

    capacity = configured_capacity(scope_dispatch_to_rerun(job.payload))
    return min(admitted, capacity.parallelism)


def _rebudget_for_admitted(job: HostedHarnessJob, admitted: int) -> None:
    """Give a simulation run the time its admitted slots need when launch grants fewer than
    submit counted on; refuse it when that no longer fits the sandbox lifetime."""
    if not (job.payload.get("metadata") or {}).get("simulation_only"):
        return
    runtime = job.payload["runtime"]
    stored = int(runtime["max_duration_seconds"])
    executions = int(scope_dispatch_to_rerun(job.payload).get("scenario_count") or 1)
    per_scenario = _run_seconds_per_scenario(job.payload.get("metadata"))
    needed = run_max_duration_seconds(
        stored, executions, admitted, seconds_per_scenario=per_scenario
    )
    if needed == stored:
        return
    _validate_provider_runtime(
        stored, needed, admitted, seconds_per_scenario=per_scenario
    )
    job.payload = {
        **job.payload,
        "runtime": {**runtime, "max_duration_seconds": needed},
    }


BUILD_PIN_KEY = "build_agent_version_id"


def _freeze_build_pin(job: HostedHarnessJob) -> None:
    """Keep the agent version a build is tied to on its first attempt, so a retry and
    the write-back land on it even when the environment's default moves meanwhile.
    An environment without one is pinned here, before the build, never after it."""
    if job.environment_id is not None or job.test_execution_id is not None:
        return
    from simulate.services.harness_agent_versions import fill_agent_pin

    if job.agent_version_id is None:
        fill_agent_pin(job)
    pinned = job.agent_version_id
    if pinned is None:
        return
    metadata = dict((job.payload or {}).get("metadata") or {})
    metadata[BUILD_PIN_KEY] = str(pinned)
    job.payload = {**(job.payload or {}), "metadata": metadata}


def frozen_build_pin(job: HostedHarnessJob) -> AgentVersion | None:
    """The version a build was frozen on, or None for a build made before pins."""
    pinned = ((job.payload or {}).get("metadata") or {}).get(BUILD_PIN_KEY)
    if not pinned:
        return None
    return AgentVersion._base_manager.filter(id=pinned).first()


def platform_set_failure(attempt: HostedHarnessAttempt) -> dict[str, Any] | None:
    """A failure the platform put on the attempt itself, which the guest's later
    terminal event or exit code must not replace."""
    failure = attempt.terminal_failure
    if (
        isinstance(failure, dict)
        and (failure.get("details") or {}).get("set_by") == "platform"
    ):
        return failure
    return None


def _fail_attempt_from_platform(
    attempt: HostedHarnessAttempt,
    *,
    stage: str,
    code: str,
    message: str,
    retryable: bool = False,
    details: dict[str, Any] | None = None,
) -> None:
    attempt.terminal_stage = "failed"
    attempt.terminal_failure = {
        "domain": "infrastructure",
        "stage": stage,
        "code": code,
        "message": message,
        "retryable": retryable,
        "details": {**(details or {}), "set_by": "platform"},
    }
    attempt.save(update_fields=["terminal_stage", "terminal_failure", "updated_at"])


APPROVED_DESIGN_NOT_USED = "approved_design_not_used"
APPROVED_DESIGN_NOT_USED_MESSAGE = (
    "The build did not use the approved design; try the build again"
)
SEED_NOT_ACCEPTED_IN_TIME = "seed_not_accepted_in_time"
SEED_NOT_ACCEPTED_IN_TIME_MESSAGE = (
    "The build did not start from the approved design in time; try the build again"
)


def fail_ignored_design(
    attempt: HostedHarnessAttempt, details: dict[str, Any] | None = None
) -> None:
    _fail_attempt_from_platform(
        attempt,
        stage="understanding_agent",
        code=APPROVED_DESIGN_NOT_USED,
        message=APPROVED_DESIGN_NOT_USED_MESSAGE,
        retryable=True,
        details=details,
    )


def fail_seed_not_accepted(
    attempt: HostedHarnessAttempt, details: dict[str, Any] | None = None
) -> None:
    """The build command never marked the handed design accepted, so the builder was
    never asked to build: it would have read the agent itself."""
    _fail_attempt_from_platform(
        attempt,
        stage="understanding_agent",
        code=SEED_NOT_ACCEPTED_IN_TIME,
        message=SEED_NOT_ACCEPTED_IN_TIME_MESSAGE,
        retryable=True,
        details=details,
    )


BUILD_REQUEST_NOT_SENT = "build_request_not_sent"
BUILD_REQUEST_NOT_SENT_MESSAGE = (
    "The build could not be asked to start from the approved design"
)


def fail_build_request_not_sent(
    attempt: HostedHarnessAttempt, error: HostedHarnessError
) -> None:
    """The build request a seeded build owed could not be put into its conversation,
    so the builder was never asked to build. The error's own code is kept, as a
    launch keeps it."""
    _fail_attempt_from_platform(
        attempt,
        stage="understanding_agent",
        code=BUILD_REQUEST_NOT_SENT,
        message=BUILD_REQUEST_NOT_SENT_MESSAGE,
        retryable=error.retryable,
        details={"cause": error.code, "exception_type": type(error).__name__},
    )


def design_ignored(attempt: HostedHarnessAttempt) -> bool:
    """A build the platform ended because it did not start from its approved design:
    the design was not used, or the build was never asked for."""
    return (platform_set_failure(attempt) or {}).get("code") in {
        APPROVED_DESIGN_NOT_USED,
        SEED_NOT_ACCEPTED_IN_TIME,
        BUILD_REQUEST_NOT_SENT,
    }


# A build whose sandbox stopped reaching the platform: it is failed, not restarted forever.
PLATFORM_UNREACHABLE = "platform_unreachable"
CONVERSATION_LEASE_LOST = "conversation_lease_lost"
_BUILD_LOST_CODES = frozenset({PLATFORM_UNREACHABLE, CONVERSATION_LEASE_LOST})


def fail_lost_build(
    attempt: HostedHarnessAttempt, *, lease_expired: bool, quiet_seconds: int
) -> None:
    """Fail a build whose harness has not reached the platform for ``quiet_seconds``. Its lease
    ran out (nothing renewed it), or the sandbox could no longer call back while the lease held."""
    minutes = max(1, quiet_seconds // 60)
    _fail_attempt_from_platform(
        attempt,
        stage=attempt.job.current_stage or "running",
        code=CONVERSATION_LEASE_LOST if lease_expired else PLATFORM_UNREACHABLE,
        message=(
            f"The build's conversation lease expired and nothing renewed it for {minutes} min"
            if lease_expired
            else f"The build's sandbox has not reached the platform for {minutes} min"
        ),
    )


def build_lost(attempt: HostedHarnessAttempt) -> bool:
    return (platform_set_failure(attempt) or {}).get("code") in _BUILD_LOST_CODES


def _check_subfolder_echo(
    attempt: HostedHarnessAttempt, payload: dict[str, Any]
) -> HostedHarnessError | None:
    """A build that named a folder must hear the harness used it; an older harness
    that built the repository root instead is an infrastructure failure, not a result.
    """
    job = attempt.job
    expected = str((job.payload.get("source") or {}).get("subfolder") or "")
    sent = payload.get("agent")
    if not expected or not isinstance(sent, dict):
        return None
    extension = (sent.get("agent") or {}).get("extension") or {}
    echoed = (extension.get("source") or {}).get("subfolder")
    if echoed == expected:
        return None
    _fail_attempt_from_platform(
        attempt,
        stage="understanding_agent",
        code="subfolder_ignored",
        message=(
            f"the build asked for folder {expected!r} but the harness read "
            + (f"{echoed!r}" if echoed else "the repository root")
        ),
    )
    return HostedHarnessError(
        "subfolder_ignored",
        "the harness did not build from the requested folder",
        status_code=422,
    )


def prepare_launch_before_sandbox(
    job_id: uuid.UUID | str,
    *,
    snapshot_digest: str | None = None,
    expected_cycle: int | None = None,
    accept_source: Callable[[HostedHarnessJob], None] | None = None,
    certify_launch: CertifyLaunch | None = None,
    create_seconds: int = 0,
) -> tuple[HostedHarnessJob, int, list[uuid.UUID]]:
    """Run pre-sandbox validation, delivered-retry settlement, parallelism admission, and
    stale-attempt superseding, ahead of a provider sandbox. A ``certify_launch``
    that lost its certification claim supersedes nothing (CertifyLaunch.hold_claim); one
    that has it keeps it for the ``create_seconds`` the sandbox may take."""
    not_registered: NothingToLaunch | None = None
    with transaction.atomic():
        job, current = _lock_for_launch(job_id, certify_launch)
        check_launch_cycle(job, expected_cycle)
        launched = attempt_already_launched(job, current)
        if launched is not None:
            not_registered = AlreadyLaunched(launched)
        else:
            delivered = _settle_delivered_retry(job, current)
            if delivered is not None:
                not_registered = RetryAlreadyDelivered(delivered)
            else:
                if certify_launch is not None:
                    certify_launch.hold_claim(job, extra_seconds=create_seconds)
                if accept_source is not None:
                    accept_source(job)
                admitted_parallelism = _apply_parallelism_admission(
                    job, snapshot_digest
                )
                _rebudget_for_admitted(job, admitted_parallelism)
                job.save(update_fields=["payload", "updated_at"])
                stale_ids: list[uuid.UUID] = []
                if job.current_attempt_number:
                    earlier = HostedHarnessAttempt.no_workspace_objects.filter(
                        job=job, attempt_number__lte=job.current_attempt_number
                    )
                    # A failed attempt of this run whose cleanup is not recorded yet
                    # would still end the job as it is, under the launch that is here.
                    superseded = Q(state__in=_UNFINISHED_ATTEMPT_STATES) | Q(
                        state=HostedHarnessAttempt.State.FAILED,
                        cleanup_verified_at__isnull=True,
                        attempt_number__gt=job.credentials_revoked_through,
                    )
                    # Also the sandbox of one a launch superseded and did not get to
                    # delete: that attempt is resumed by nobody.
                    stale_ids = list(
                        earlier.filter(
                            superseded | Q(state=HostedHarnessAttempt.State.SUPERSEDED),
                            provider_ref__isnull=False,
                            cleanup_verified_at__isnull=True,
                        )
                        .exclude(provider_ref="")
                        .values_list("id", flat=True)
                    )
                    earlier.filter(superseded).update(
                        state=HostedHarnessAttempt.State.SUPERSEDED
                    )
    if not_registered is not None:
        raise not_registered
    return job, admitted_parallelism, stale_ids


# Job metadata only the platform writes: the ask a started guest still waits for.
DISPATCH_FOLLOW_UP = "dispatch_follow_up"
# Job metadata only the platform writes. Every explicit rerun advances it, so a launch
# left over from an earlier run never matches a later one, even when neither registered
# an attempt and attempt_cycle_start (the retry budget's start) is the same for both.
LAUNCH_GENERATION = "launch_generation"


def launch_cycle(job: HostedHarnessJob) -> int:
    """The fence every launch of ``job``'s current run carries."""
    metadata = job.payload.get("metadata") or {}
    generation = metadata.get(LAUNCH_GENERATION)
    if type(generation) is int:
        return generation
    start = metadata.get("attempt_cycle_start")
    return start if type(start) is int else 1


def next_run_cycle(job: HostedHarnessJob) -> dict[str, int]:
    """The metadata an explicit rerun of ``job`` starts with: the retry budget of a new
    run, and a launch fence that no earlier launch of the job carries."""
    return {
        "attempt_cycle_start": job.current_attempt_number + 1,
        LAUNCH_GENERATION: launch_cycle(job) + 1,
    }


def check_launch_cycle(job: HostedHarnessJob, expected: int | None) -> None:
    if expected is not None and launch_cycle(job) != expected:
        raise LaunchOutdated(
            "launch_cycle_superseded", "A newer run owns this launch", status_code=409
        )


def register_attempt(
    job_id: uuid.UUID | str,
    *,
    endpoint_base_url: str,
    provider_ref: str | None = None,
    snapshot_name: str | None = None,
    snapshot_digest: str | None = None,
    resume_launched: bool = False,
    attempt_id: uuid.UUID | None = None,
    initial_state: str | None = None,
    expected_cycle: int | None = None,
    accept_source: Callable[[HostedHarnessJob], None] | None = None,
    certify_launch: CertifyLaunch | None = None,
) -> AttemptCapability:
    """Register a job's next attempt. A retry reads its calls here, under the job's lock,
    not only at cleanup: a result that landed in between takes its call out, and when
    none is left the Run is settled and RetryAlreadyDelivered is raised.

    With ``resume_launched`` (the gateway's launch), a job that is settled, or whose
    current attempt's guest has started, gets no new attempt: AlreadyLaunched hands
    that attempt back, so a launch replayed after its response was lost does not run
    and charge the same calls again.

    The attempt of a ``certify_launch`` that claimed its bundle is registered only while
    that claim stands, and with a renewed lease (see CertifyLaunch.hold_claim): nothing
    is registered once another launch of the job, or another run, took the bundle over.
    """
    with transaction.atomic():
        # The locks are held until the attempt is registered, so no result of the
        # previous attempt lands between this read and the new attempt superseding it.
        job, current = _lock_for_launch(job_id, certify_launch)
        check_launch_cycle(job, expected_cycle)
        launched = attempt_already_launched(job, current) if resume_launched else None
        if launched is not None:
            not_registered: NothingToLaunch = AlreadyLaunched(launched)
        else:
            delivered = _settle_delivered_retry(job, current)
            if delivered is None:
                if certify_launch is not None:
                    certify_launch.hold_claim(job)
                if accept_source is not None:
                    accept_source(job)
                return _register_attempt(
                    job_id,
                    endpoint_base_url=endpoint_base_url,
                    provider_ref=provider_ref,
                    snapshot_name=snapshot_name,
                    snapshot_digest=snapshot_digest,
                    attempt_id=attempt_id,
                    initial_state=initial_state,
                )
            not_registered = RetryAlreadyDelivered(delivered)
    raise not_registered


def register_stopped_attempt(
    job_id: uuid.UUID | str,
    *,
    endpoint_base_url: str,
    provider_ref: str,
    snapshot_name: str | None,
    snapshot_digest: str | None,
    attempt_id: uuid.UUID,
    expected_cycle: int,
    expected_attempt_number: int,
) -> AttemptCapability:
    """Register the attempt of a launch that was stopped once it had a sandbox, for that
    Stop to end. It is decided under the locks registration takes, by the run and the
    attempt number the launch began with. LaunchStopped is raised for a job that has
    ended, and LaunchOutdated for one that was queued again, has another attempt or has
    no Stop left to end: the job is another launch's, and nothing is registered over it.
    """
    try:
        with transaction.atomic():
            job, _current = _lock_job_and_current_attempt(job_id)
            check_launch_cycle(job, expected_cycle)
            if job.state in _TERMINAL_STATES:
                raise LaunchStopped()
            if (
                job.cancel_requested_at is None
                or job.current_attempt_number != expected_attempt_number
            ):
                raise launch_superseded()
            return _register_attempt(
                job_id,
                endpoint_base_url=endpoint_base_url,
                provider_ref=provider_ref,
                snapshot_name=snapshot_name,
                snapshot_digest=snapshot_digest,
                attempt_id=attempt_id,
            )
    except HostedHarnessJob.DoesNotExist:
        # Deleted once it was stopped: no attempt is left to end.
        raise LaunchStopped() from None


def _lock_for_launch(
    job_id: uuid.UUID | str, certify_launch: CertifyLaunch | None
) -> tuple[HostedHarnessJob, HostedHarnessAttempt | None]:
    """The locks a launch decides under: the job's and its current attempt's. A
    ``certify_launch`` reads and renews its claim under the bundle's lock too, also one
    that has released its claim. That lock comes after these, so the environment's comes
    first, in the order every other writer of the three takes them."""
    if certify_launch is not None:
        lock_environment_of(HostedHarnessJob.no_workspace_objects.get(id=job_id))
    return _lock_job_and_current_attempt(job_id)


def _lock_job_and_current_attempt(
    job_id: uuid.UUID | str,
) -> tuple[HostedHarnessJob, HostedHarnessAttempt | None]:
    """Lock a job and its current attempt in the order receipts, events, manifests and
    cleanup take them: the attempt joined with its job, in one statement. Taking the job
    first here would wait on them in the opposite order."""
    while True:
        number = (
            HostedHarnessJob.no_workspace_objects.filter(id=job_id)
            .values_list("current_attempt_number", flat=True)
            .get()
        )
        if not number:
            job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=job_id
            )
            if not job.current_attempt_number:
                return job, None
            continue
        current = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(job_id=uuid.UUID(str(job_id)), attempt_number=number)
        )
        # Registration moves the number only under these locks; re-read if one did.
        if current.job.current_attempt_number == number:
            return current.job, current


# The job states a launch registers from: a new or re-run job, and a retry.
_AWAITING_LAUNCH = frozenset(
    {
        HostedHarnessJob.State.RECEIVED,
        HostedHarnessJob.State.QUEUED,
        HostedHarnessJob.State.WAITING_FOR_CAPACITY,
        HostedHarnessJob.State.ADMITTED,
        HostedHarnessJob.State.RETRY_WAIT,
    }
)
# The attempt states a launch supersedes.
_UNFINISHED_ATTEMPT_STATES = (
    HostedHarnessAttempt.State.REGISTERED,
    HostedHarnessAttempt.State.PROVISIONING,
    HostedHarnessAttempt.State.RUNNING,
    HostedHarnessAttempt.State.FINALIZING,
    HostedHarnessAttempt.State.CLEANING_UP,
)
# An attempt whose guest a launch started and whose sandbox is not yet cleaned up.
_GUEST_STARTED = frozenset(
    {
        HostedHarnessAttempt.State.RUNNING,
        HostedHarnessAttempt.State.FINALIZING,
        HostedHarnessAttempt.State.CLEANING_UP,
    }
)


def attempt_already_launched(
    job: HostedHarnessJob, current: HostedHarnessAttempt | None
) -> HostedHarnessAttempt | None:
    """The attempt a launch of ``job`` hands back instead of registering one, or None when
    the job is waiting for a launch.

    A settled job keeps the attempt it ended with. A job whose current attempt's guest
    was started has been launched already. An attempt that never got as far as its
    guest (the launch died before the entrypoint ran) ran nothing, and is replaced as
    before.

    A job whose Stop was requested, or that is settled with no attempt at all, has
    nothing to launch and nothing to hand back: LaunchStopped is raised, so no source is
    acquired and no sandbox is created for it.
    """
    if job.state in _TERMINAL_STATES:
        if current is None:
            raise LaunchStopped()
        return current
    if (
        current is not None
        and job.state not in _AWAITING_LAUNCH
        and current.cleanup_verified_at is None
    ):
        if current.state in _GUEST_STARTED:
            return current
        # A worker from before the dispatch claim may have died after submission.
        # A receipt, or any event the platform accepted from the attempt (such as a
        # call connecting), is positive evidence that its provisioned guest did start.
        if (
            current.state == HostedHarnessAttempt.State.PROVISIONING
            and current.provider_ref
            and (
                HostedHarnessReceipt.no_workspace_objects.filter(
                    attempt=current
                ).exists()
                or HostedHarnessEvent.no_workspace_objects.filter(
                    attempt=current, accepted=True
                ).exists()
            )
        ):
            return current
    if job.cancel_requested_at is not None:
        raise LaunchStopped()
    return None


def launched_attempt(
    job_id: uuid.UUID | str, *, expected_cycle: int | None = None
) -> HostedHarnessAttempt | None:
    """attempt_already_launched read without locks, so a launch that has nothing to do
    stops before it acquires source or writes to the job. Registration decides again
    under the locks."""
    job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    check_launch_cycle(job, expected_cycle)
    current = (
        HostedHarnessAttempt.no_workspace_objects.filter(
            job=job, attempt_number=job.current_attempt_number
        ).first()
        if job.current_attempt_number
        else None
    )
    launched = attempt_already_launched(job, current)
    if launched is not None:
        launched.job = job
    return launched


def _settle_delivered_retry(
    job: HostedHarnessJob, previous: HostedHarnessAttempt | None
) -> HostedHarnessAttempt | None:
    """For a retry of the locked job, narrow it to the calls still without a result.

    Returns the previous attempt when every call it was retried for has delivered its
    result since cleanup: the job is then ended as record_cleanup ends one whose results
    are all in, and nothing is left to run.
    """
    from simulate.services.sandbox_admission import (
        CAPACITY_WAIT_FROM_KEY,
        CAPACITY_WAIT_FROM_RETRY,
    )

    metadata = (job.payload or {}).get("metadata") or {}
    retry_wait_origin = job.state == HostedHarnessJob.State.RETRY_WAIT or (
        job.state
        in {
            HostedHarnessJob.State.WAITING_FOR_CAPACITY,
            HostedHarnessJob.State.ADMITTED,
        }
        and metadata.get(CAPACITY_WAIT_FROM_KEY) == CAPACITY_WAIT_FROM_RETRY
    )
    if previous is None or not retry_wait_origin:
        return None
    missing = executions_without_result(job, previous.attempt_number)
    if missing != []:
        if missing:
            _narrow_retry_scope(job, missing)
            job.save(update_fields=["payload", "updated_at"])
        return None
    keep_delivered_attempt(previous)
    # Its sandbox was verified gone at cleanup, so whatever its ending (a guest's own
    # failed or canceled one landing late included) the attempt is over, not finalizing.
    if previous.state != HostedHarnessAttempt.State.SUPERSEDED:
        previous.state = _attempt_terminal_state(previous)
        previous.save(update_fields=["state", "updated_at"])
    _settle_job(job, previous, timezone.now())
    logger.info(
        "hosted_retry_settled_with_every_result_in",
        job_id=str(job.id),
        attempt_id=str(previous.id),
    )
    previous.job = job
    return previous


def _register_attempt(
    job_id: uuid.UUID | str,
    *,
    endpoint_base_url: str,
    provider_ref: str | None = None,
    snapshot_name: str | None = None,
    snapshot_digest: str | None = None,
    attempt_id: uuid.UUID | None = None,
    initial_state: str | None = None,
) -> AttemptCapability:
    from simulate.services.harness_releases import reset_approval
    from simulate.services.sandbox_admission import CAPACITY_WAIT_FROM_KEY

    now = timezone.now()
    token = secrets.token_urlsafe(32)
    fence = secrets.token_urlsafe(32)
    with transaction.atomic():
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job_id)
        if (job.payload or {}).get("metadata", {}).get(CAPACITY_WAIT_FROM_KEY):
            payload = dict(job.payload or {})
            metadata = dict(payload.get("metadata") or {})
            metadata.pop(CAPACITY_WAIT_FROM_KEY, None)
            payload["metadata"] = metadata
            job.payload = payload
        # AUTHORITATIVE W>1 admission gate (C4 §4 pin ii / §5, decision D23).
        # register_attempt is the single chokepoint every attempt crosses — fresh
        # create, rerun_saved, harness_sandbox.rerun, and gateway retry all reach
        # here — so the shared guard runs here regardless of how the attempt was
        # requested. A denied W>1 is admitted at 1 and the clamp is recorded on
        # the job metadata; the job's stored REQUESTED value
        # (job.payload.runtime.parallelism) is preserved so a later rerun
        # re-evaluates honestly against the then-current flag/digest. A saved W=4
        # job therefore reruns at W=1 when the flag/digest no longer qualify. The
        # admitted value is returned on the capability so the gateway applies it
        # verbatim (single source of truth) instead of re-deriving the guard.
        admitted_parallelism = _apply_parallelism_admission(job, snapshot_digest)
        _rebudget_for_admitted(job, admitted_parallelism)
        previous_number = job.current_attempt_number
        attempt_number = previous_number + 1
        if previous_number:
            HostedHarnessAttempt.no_workspace_objects.filter(
                job=job,
                attempt_number__lte=previous_number,
                state__in=(
                    HostedHarnessAttempt.State.REGISTERED,
                    HostedHarnessAttempt.State.PROVISIONING,
                    HostedHarnessAttempt.State.RUNNING,
                    HostedHarnessAttempt.State.FINALIZING,
                    HostedHarnessAttempt.State.CLEANING_UP,
                ),
            ).update(state=HostedHarnessAttempt.State.SUPERSEDED)
        runnable_deadline = now + timedelta(seconds=_active_attempt_budget_seconds(job))
        expires_at = runnable_deadline + timedelta(seconds=_TOKEN_TAIL_SECONDS)
        attempt_kwargs: dict[str, Any] = {
            "job": job,
            "attempt_number": attempt_number,
            "token_hash": hash_secret(token),
            "fence_hash": hash_secret(fence),
            "expires_at": expires_at,
            "provider_ref": provider_ref,
            "snapshot_name": snapshot_name,
            "snapshot_digest": snapshot_digest,
        }
        if attempt_id is not None:
            attempt_kwargs["id"] = attempt_id
        if initial_state is not None and job.cancel_requested_at is None:
            attempt_kwargs["state"] = initial_state
        attempt = HostedHarnessAttempt.no_workspace_objects.create(**attempt_kwargs)
        job.current_attempt_number = attempt_number
        if attempt_number == 1:
            _freeze_build_pin(job)
        else:
            reset_approval(job)
        if job.cancel_requested_at is not None:
            # A launch never gets here with a Stop requested (register_attempt raises
            # LaunchStopped first); a caller that registers anyway keeps the stop.
            job.state = job.current_stage = HostedHarnessJob.State.CLEANING_UP
        else:
            job.state = HostedHarnessJob.State.PROVISIONING
            # Keep source acquisition progress, but not a prior attempt's ending.
            if job.current_stage not in {
                "queued",
                "acquiring_source",
                "understanding_agent",
            }:
                job.current_stage = "queued"
        job.failure = None
        job.terminal_at = None
        job.deadline_at = runnable_deadline
        job.save(
            update_fields=[
                "current_attempt_number",
                "agent_version",
                "payload",
                "state",
                "current_stage",
                "failure",
                "terminal_at",
                "deadline_at",
                "updated_at",
            ]
        )
        if job.test_execution_id:
            execution = (
                TestExecution.no_workspace_objects.select_for_update()
                .filter(id=job.test_execution_id)
                .first()
            )
            if execution is not None:
                execution.status = TestExecution.ExecutionStatus.RUNNING
                execution.completed_at = None
                execution.error_reason = None
                execution.execution_metadata = with_result_sink(
                    execution.execution_metadata, HOSTED_HARNESS_RESULT_SINK
                )
                execution.save(
                    update_fields=[
                        "status",
                        "completed_at",
                        "error_reason",
                        "execution_metadata",
                        "updated_at",
                    ]
                )
            from simulate.selectors.live_run import invalidate_live_run_snapshot

            invalidate_live_run_snapshot(job.test_execution_id)

    base = endpoint_base_url.rstrip("/")
    prefix = f"{base}/simulate/api/harness/attempts/{attempt.id}"
    document = {
        "schema_version": _CAPABILITY_SCHEMA_VERSION,
        "job_id": str(job.id),
        "attempt_id": str(attempt.id),
        "attempt_number": attempt.attempt_number,
        "fence": fence,
        "expires_at": _rfc3339(attempt.expires_at),
        "token": token,
        "endpoints": {
            "events": f"{prefix}/events/",
            "results": f"{prefix}/results/",
            "artifacts": f"{prefix}/artifacts/",
            "scenarios": f"{prefix}/scenarios/",
            "ingress": f"{prefix}/ingress/",
        },
    }
    return AttemptCapability(
        attempt=attempt,
        token=token,
        fence=fence,
        document=document,
        admitted_parallelism=admitted_parallelism,
    )


def activate_attempt_capability(capability: AttemptCapability) -> AttemptCapability:
    """Start the guest's time budget immediately before its capability is uploaded.

    A managed sandbox can take a long time to create or accept source uploads. The
    token is not available to the guest during that work, so charging that time
    against the guest's deadline can expire an otherwise healthy run before its
    first call. This is only for the unissued, provisioning capability; it must
    never extend a running guest's access.
    """

    with transaction.atomic():
        attempt = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(id=capability.attempt.id)
        )
        job = attempt.job
        # A Stop during the uploads before this point gets no token issued.
        _refuse_stopped_launch(job)
        if (
            attempt.state != HostedHarnessAttempt.State.PROVISIONING
            or not attempt.provider_ref
            or job.current_attempt_number != attempt.attempt_number
            or attempt_displaced(attempt, job)
        ):
            raise HostedHarnessError(
                "attempt_capability_activation_invalid",
                "Only the current, provisioned attempt can be activated",
            )
        runnable_deadline = timezone.now() + timedelta(
            seconds=_active_attempt_budget_seconds(job)
        )
        attempt.expires_at = runnable_deadline + timedelta(seconds=_TOKEN_TAIL_SECONDS)
        attempt.save(update_fields=["expires_at", "updated_at"])
        job.deadline_at = runnable_deadline
        job.save(update_fields=["deadline_at", "updated_at"])

    return AttemptCapability(
        attempt=attempt,
        token=capability.token,
        fence=capability.fence,
        document={
            **capability.document,
            "expires_at": _rfc3339(attempt.expires_at),
        },
        admitted_parallelism=capability.admitted_parallelism,
    )


def _refuse_stopped_launch(job: HostedHarnessJob) -> None:
    """Raise LaunchStopped when the locked ``job`` had a Stop requested or settled:
    a launch past registration then starts nothing more for it."""
    if job.cancel_requested_at is not None or job.state in _TERMINAL_STATES:
        raise LaunchStopped()


def claim_dispatch(
    attempt: HostedHarnessAttempt,
    *,
    expected_cycle: int,
    follow_up: str | None,
    endpoint_base_url: str,
) -> bool:
    """Claim the start of ``attempt``'s guest (RUNNING) immediately before its command
    is submitted, in one transaction holding the attempt's and its job's locks.

    A Stop (a person's, a revoked key's or any other) is recorded under the job's lock.
    One that committed first, or a settled job, starts no guest: LaunchStopped is
    raised. A Stop that commits after the claim finds a running guest and stops it.
    An attempt that is no longer the job's current, provisioned one, or a launch a
    newer run took over, is not claimed (False): whatever moved it on owns it.

    ``follow_up`` names the ask the guest waits for after it starts; it is kept on the
    job until delivered, so a launch replayed after this worker died still sends it.
    """
    with transaction.atomic():
        # Locked as receipts, events and cleanup lock them: the attempt with its job.
        locked = (
            HostedHarnessAttempt.no_workspace_objects.select_for_update()
            .select_related("job")
            .get(id=attempt.id)
        )
        job = locked.job
        _refuse_stopped_launch(job)
        if (
            locked.state != HostedHarnessAttempt.State.PROVISIONING
            or locked.cleanup_verified_at is not None
            or job.current_attempt_number != locked.attempt_number
            or launch_cycle(job) != expected_cycle
        ):
            return False
        now = timezone.now()
        locked.state = HostedHarnessAttempt.State.RUNNING
        locked.heartbeat_at = now
        locked.save(update_fields=["state", "heartbeat_at", "updated_at"])
        if follow_up is not None:
            job.payload = {
                **job.payload,
                "metadata": {
                    **(job.payload.get("metadata") or {}),
                    DISPATCH_FOLLOW_UP: {
                        "attempt_id": str(locked.id),
                        "ask": follow_up,
                        "endpoint_base_url": endpoint_base_url,
                    },
                },
            }
            job.save(update_fields=["payload", "updated_at"])
    attempt.state = locked.state
    attempt.heartbeat_at = locked.heartbeat_at
    return True


def pending_follow_up(
    job: HostedHarnessJob, attempt: HostedHarnessAttempt
) -> str | None:
    """The ask ``attempt``'s guest was started for and that is not yet delivered."""
    record = (job.payload.get("metadata") or {}).get(DISPATCH_FOLLOW_UP)
    if not isinstance(record, dict) or record.get("attempt_id") != str(attempt.id):
        return None
    ask = record.get("ask")
    return ask if isinstance(ask, str) else None


def follow_up_delivered(attempt: HostedHarnessAttempt) -> None:
    """Forget the delivered ask of ``attempt``'s guest (claim_dispatch)."""
    with transaction.atomic():
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=attempt.job_id
        )
        if pending_follow_up(job, attempt) is None:
            return
        metadata = dict(job.payload.get("metadata") or {})
        metadata.pop(DISPATCH_FOLLOW_UP)
        job.payload = {**job.payload, "metadata": metadata}
        job.save(update_fields=["payload", "updated_at"])


_TERMINAL_STATES = frozenset(
    {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)
# The states a job never leaves, for other modules to read.
TERMINAL_JOB_STATES = _TERMINAL_STATES


FIX_SIBLING_CANCEL_REASON = "fix_sibling_canceled"
# How a pair check (harness_versioning.validation) stops its own job: a newer default
# move replaced the one it was checking for, or it ran past its deadline.
SUPERSEDED_MOVE_CANCEL_REASON = "superseded_move"
CHECK_TIMED_OUT_CANCEL_REASON = "validation_timed_out"
# How an RL "train my model" run stops when its API key is disabled or deleted, or its
# environment is unlocked: its episodes are cancelled and not scored.
RL_KEY_REVOKED_CANCEL_REASON = "rl_key_revoked"
RL_UNLOCKED_CANCEL_REASON = "rl_unlocked"
RUN_CREDIT_LIMIT_CANCEL_REASON = "credit_limit"
RL_TRAINER_CANCELLED_REASON = "trainer_cancelled"
RL_POLICY_NOT_ROUTED_REASON = "policy_not_routed"
RL_TRAINER_UNREACHABLE_REASON = "trainer_policy_unreachable"


def delete_environment(
    job: HostedHarnessJob, *, reason: str = DELETE_CANCEL_REASON
) -> None:
    """Hide an environment and request cleanup for every live hosted sandbox. One still
    waiting for its design to be approved, or held for its version's check, never
    started, so it is closed in place. Its active Epoch is asked to stop, so its engine
    makes no more billed model calls."""
    from simulate.temporal.client import cancel_hosted_harness_gateway_workflow

    jobs_to_cancel = []
    inline_canceled_ids = []
    parent_cancel_id = None
    with transaction.atomic():
        # The Epochs before the environment: an engine's check run locks its Epoch, then
        # the environment, and the same order here cannot deadlock with it.
        active_fixes = list(
            AgentFixRun.no_workspace_objects.select_for_update()
            .filter(environment_id=job.id, state__in=AgentFixRun.ACTIVE_STATES)
            .order_by("id")
        )
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        from simulate.services.public_benchmarks import assert_benchmark_mutable

        assert_benchmark_mutable(locked)
        from simulate.services.harness_versioning.locked_versions import (
            require_no_locked_version,
        )

        require_no_locked_version(locked)
        from simulate.services.harness_versioning.nudges import (
            close_environment_nudges,
        )

        close_environment_nudges(locked, code="environment_deleted")
        from simulate.services.harness_readiness import fix_runs

        fix_runs.close_active(
            locked,
            state="stopped",
            code="environment_deleted",
            message="The environment was deleted",
        )
        # Once the environment is gone its Epoch can no longer be reached to stop it.
        from simulate.services.agent_fix_runs import request_stop

        for fix_run in active_fixes:
            request_stop(fix_run)

        # Its evidence imports go with it, and a transcript's stored text with them.
        # One still drafting keeps its drafting chat until that is forgotten too.
        from simulate.services.evidence_drafts import forget_later

        for evidence_import in EvidenceImport.no_workspace_objects.filter(
            environment=locked, deleted=False
        ):
            evidence_import.delete()
            if evidence_import.drafting_job_id is not None:
                transaction.on_commit(
                    partial(
                        forget_later,
                        str(evidence_import.id),
                        str(evidence_import.drafting_job_id),
                    )
                )
        active_children = list(
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(environment=locked)
            .exclude(state__in=_TERMINAL_STATES)
            .order_by("id")
        )
        for child in active_children:
            was_waiting = child.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
            child = request_cancellation(child, DELETE_CANCEL_REASON)
            if child.state not in _TERMINAL_STATES:
                jobs_to_cancel.append(str(child.id))
            elif was_waiting:
                inline_canceled_ids.append(str(child.id))

        if locked.state in _TERMINAL_STATES:
            _soft_delete(locked)
        elif _never_started(locked):
            _close_unstarted(locked, reason)
        else:
            was_waiting = locked.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
            locked = request_cancellation(locked, reason)
            if locked.state in _TERMINAL_STATES:
                if not locked.deleted:
                    _soft_delete(locked)
                if was_waiting:
                    inline_canceled_ids.append(str(locked.id))
            else:
                parent_cancel_id = str(locked.id)
                jobs_to_cancel.append(parent_cancel_id)

    for job_id in inline_canceled_ids:
        try:
            cancel_hosted_harness_gateway_workflow(job_id)
        except Exception:
            logger.warning(
                "hosted_harness_inline_cancel_signal_failed",
                job_id=job_id,
                exc_info=True,
            )

    from simulate.services.live_view_flag import live_view_enabled
    from simulate.tasks.hosted_harness_cancel import schedule_deferred_harness_cancel

    environment_org_id = getattr(job, "organization_id", None)
    for job_id in jobs_to_cancel:
        try:
            cancel_hosted_harness_gateway_workflow(job_id)
        except Exception:
            logger.exception("hosted_harness_delete_cancel_failed", job_id=job_id)
            if not live_view_enabled(
                org=environment_org_id
            ) or not schedule_deferred_harness_cancel(
                job_id, reason=DELETE_CANCEL_REASON
            ):
                try:
                    from simulate.services.hosted_harness_gateway import (
                        HostedHarnessGateway,
                    )

                    cancel_job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
                    HostedHarnessGateway(require_provider=False).cancel(
                        cancel_job, reason=DELETE_CANCEL_REASON
                    )
                except Exception:
                    logger.exception(
                        "hosted_harness_delete_direct_cancel_failed", job_id=job_id
                    )
                    if job_id == parent_cancel_id:
                        still_visible = HostedHarnessJob.no_workspace_objects.filter(
                            id=job_id
                        ).first()
                        if still_visible is not None:
                            _soft_delete(still_visible)


def _close_build_source_review(job: HostedHarnessJob) -> None:
    from simulate.services.harness_source_reviews import close_owner_review

    close_owner_review(job)


def _never_started(job: HostedHarnessJob) -> bool:
    from simulate.services.harness_design_review import design_review_pending
    from simulate.services.harness_held_builds import is_held

    return job.state == HostedHarnessJob.State.RECEIVED and (
        design_review_pending(job) or is_held(job)
    )


def _close_unstarted(job: HostedHarnessJob, reason: str) -> None:
    from simulate.services.harness_build_checkpoint import (
        clear_build_checkpoint_on_commit,
    )
    from simulate.services.harness_design_review import close_open_review
    from simulate.services.harness_held_builds import is_held, unheld_payload

    validate_cancellation_reason(reason)
    if close_open_review(job):
        _close_build_source_review(job)
    if is_held(job):
        job.payload = unheld_payload(job)
    clear_build_checkpoint_on_commit(job)
    now = timezone.now()
    job.state = HostedHarnessJob.State.CANCELED
    job.cancel_requested_at = now
    job.cancel_reason = reason
    job.terminal_at = now
    job.deleted = True
    job.deleted_at = now
    job.save(
        update_fields=[
            "payload",
            "state",
            "cancel_requested_at",
            "cancel_reason",
            "terminal_at",
            "deleted",
            "deleted_at",
            "updated_at",
        ]
    )
    schedule_job_sandbox_key_retirement(job.id)
    _hide_run_test(job)


def _soft_delete(job: HostedHarnessJob) -> None:
    from simulate.services.harness_build_checkpoint import (
        clear_build_checkpoint_on_commit,
    )

    job.deleted = True
    job.deleted_at = timezone.now()
    checkpoint_fields = clear_build_checkpoint_on_commit(job)
    job.save(update_fields=["deleted", "deleted_at", "updated_at", *checkpoint_fields])
    _hide_run_test(job)


_ALK_SCENARIO_ORIGINS = (GROUPED_SCENARIOS_ORIGIN, "alk_sdk_ingestion")
_BINDING_DIGEST_LOOKUP = "payload__metadata__release_composition__binding__digest"
_BINDING_VERSION_LOOKUP = (
    "payload__metadata__release_composition__binding__agent__agent_version_id"
)


def _parse_uuid(value: object) -> uuid.UUID | None:
    if isinstance(value, uuid.UUID):
        return value
    if not isinstance(value, str) or not value:
        return None
    try:
        return uuid.UUID(value)
    except ValueError:
        return None


def _collect_uuids(target: set[uuid.UUID], values: Iterable[uuid.UUID | None]) -> None:
    for value in values:
        if value is not None:
            target.add(value)


def _release_composition_binding(
    job: HostedHarnessJob,
) -> tuple[str | None, uuid.UUID | None]:
    """Return ``(binding_digest, agent_version_id)`` from a composition payload."""
    payload = job.payload if isinstance(job.payload, dict) else {}
    metadata = payload.get("metadata")
    if not isinstance(metadata, dict):
        return None, None
    composition = metadata.get("release_composition")
    if not isinstance(composition, dict):
        return None, None
    binding = composition.get("binding")
    if not isinstance(binding, dict):
        return None, None
    raw_digest = binding.get("digest")
    digest = raw_digest if isinstance(raw_digest, str) and raw_digest else None
    agent = binding.get("agent")
    agent_version_id = (
        _parse_uuid(agent.get("agent_version_id")) if isinstance(agent, dict) else None
    )
    return digest, agent_version_id


def _hide_run_test(job: HostedHarnessJob) -> None:
    """Soft-delete an environment's run test and exclusively owned child records.

    Run and child jobs share the environment's run test and scenarios, so only
    the environment job itself may cascade-delete them. Records still referenced
    by another live environment, run test, or scenario are left intact.
    """
    if job.environment_id is not None:
        return
    from model_hub.models.choices import DatasetSourceChoices
    from model_hub.models.develop_dataset import Dataset
    from simulate.models.harness_release import HarnessAgentBinding, HostedAgentSpec
    from simulate.models.run_test import RunTest
    from simulate.models.scenarios import Scenarios
    from simulate.models.simulator_agent import SimulatorAgent

    now = timezone.now()
    with transaction.atomic():
        job_ids: list[uuid.UUID] = [job.id]
        job_ids.extend(
            HostedHarnessJob._base_manager.filter(environment_id=job.id).values_list(
                "id", flat=True
            )
        )
        run_test_id = job.run_test_id

        candidate_sim_ids: set[uuid.UUID] = set()
        candidate_agent_version_ids: set[uuid.UUID] = set()
        if job.agent_version_id is not None:
            candidate_agent_version_ids.add(job.agent_version_id)

        exec_ids: set[uuid.UUID] = set()
        candidate_scenario_ids: set[uuid.UUID] = set()

        if run_test_id is not None:
            run_test_meta = (
                RunTest._base_manager.filter(id=run_test_id)
                .values_list("agent_version_id", "simulator_agent_id")
                .first()
            )
            if run_test_meta is not None:
                rt_agent_version_id, rt_sim_id = run_test_meta
                if rt_agent_version_id is not None:
                    candidate_agent_version_ids.add(rt_agent_version_id)
                if rt_sim_id is not None:
                    candidate_sim_ids.add(rt_sim_id)
            exec_ids.update(
                TestExecution.no_workspace_objects.filter(
                    run_test_id=run_test_id, deleted=False
                ).values_list("id", flat=True)
            )
            candidate_scenario_ids.update(
                Scenarios.no_workspace_objects.filter(
                    run_tests__id=run_test_id,
                    organization_id=job.organization_id,
                    deleted=False,
                ).values_list("id", flat=True)
            )

        _collect_uuids(
            exec_ids,
            HostedHarnessJob._base_manager.filter(
                id__in=job_ids, test_execution_id__isnull=False
            ).values_list("test_execution_id", flat=True),
        )

        call_ids: set[uuid.UUID] = set()
        if exec_ids:
            call_ids.update(
                CallExecution.no_workspace_objects.filter(
                    test_execution_id__in=exec_ids, deleted=False
                ).values_list("id", flat=True)
            )
            _collect_uuids(
                candidate_sim_ids,
                TestExecution._base_manager.filter(
                    id__in=exec_ids, simulator_agent_id__isnull=False
                ).values_list("simulator_agent_id", flat=True),
            )

        scen_rows = HostedHarnessScenario._base_manager.filter(job_id__in=job_ids)
        for scen_id, scen_call_id in scen_rows.values_list(
            "scenario_id", "call_execution_id"
        ):
            if scen_id is not None:
                candidate_scenario_ids.add(scen_id)
            if scen_call_id is not None:
                call_ids.add(scen_call_id)

        exec_rows = HostedHarnessExecution._base_manager.filter(job_id__in=job_ids)
        exec_calls = exec_rows.values_list("call_execution_id", flat=True)
        _collect_uuids(call_ids, exec_calls)

        if run_test_id is not None:
            RunTest.no_workspace_objects.filter(id=run_test_id, deleted=False).update(
                deleted=True, deleted_at=now, updated_at=now
            )
        if call_ids:
            CallExecution.no_workspace_objects.filter(
                id__in=call_ids, deleted=False
            ).update(deleted=True, deleted_at=now, updated_at=now)
        if exec_ids:
            TestExecution.no_workspace_objects.filter(
                id__in=exec_ids, deleted=False
            ).update(deleted=True, deleted_at=now, updated_at=now)
        HostedHarnessScenario.no_workspace_objects.filter(
            job_id__in=job_ids, deleted=False
        ).update(deleted=True, deleted_at=now, updated_at=now)

        if candidate_scenario_ids:
            alk_scenarios = list(
                Scenarios.no_workspace_objects.filter(
                    id__in=candidate_scenario_ids,
                    organization_id=job.organization_id,
                    deleted=False,
                    metadata__origin__in=_ALK_SCENARIO_ORIGINS,
                ).values_list("id", "dataset_id", "simulator_agent_id")
            )
            alk_scenario_ids = {row[0] for row in alk_scenarios}
            if alk_scenario_ids:
                shared_by_run_test = set(
                    Scenarios.no_workspace_objects.filter(
                        id__in=alk_scenario_ids, run_tests__deleted=False
                    ).values_list("id", flat=True)
                )
                shared_by_harness: set[uuid.UUID] = set()
                _collect_uuids(
                    shared_by_harness,
                    HostedHarnessScenario.no_workspace_objects.filter(
                        scenario_id__in=alk_scenario_ids,
                        deleted=False,
                        job__deleted=False,
                    )
                    .exclude(job_id__in=job_ids)
                    .values_list("scenario_id", flat=True),
                )
                owned_scenario_ids = (
                    alk_scenario_ids - shared_by_run_test - shared_by_harness
                )
                if owned_scenario_ids:
                    Scenarios.no_workspace_objects.filter(
                        id__in=owned_scenario_ids, deleted=False
                    ).update(deleted=True, deleted_at=now, updated_at=now)
                    candidate_dataset_ids: set[uuid.UUID] = set()
                    for scenario_id, dataset_id, sim_id in alk_scenarios:
                        if scenario_id not in owned_scenario_ids:
                            continue
                        if dataset_id is not None:
                            candidate_dataset_ids.add(dataset_id)
                        if sim_id is not None:
                            candidate_sim_ids.add(sim_id)
                    if candidate_dataset_ids:
                        shared_dataset_ids: set[uuid.UUID] = set()
                        _collect_uuids(
                            shared_dataset_ids,
                            Scenarios.no_workspace_objects.filter(
                                dataset_id__in=candidate_dataset_ids, deleted=False
                            ).values_list("dataset_id", flat=True),
                        )
                        owned_dataset_ids = candidate_dataset_ids - shared_dataset_ids
                        if owned_dataset_ids:
                            Dataset.no_workspace_objects.filter(
                                id__in=owned_dataset_ids,
                                organization_id=job.organization_id,
                                source=DatasetSourceChoices.SCENARIO.value,
                                deleted=False,
                            ).update(deleted=True, deleted_at=now, updated_at=now)

        if candidate_sim_ids:
            still_in_use_sims: set[uuid.UUID] = set()
            _collect_uuids(
                still_in_use_sims,
                RunTest.no_workspace_objects.filter(
                    simulator_agent_id__in=candidate_sim_ids, deleted=False
                ).values_list("simulator_agent_id", flat=True),
            )
            _collect_uuids(
                still_in_use_sims,
                Scenarios.no_workspace_objects.filter(
                    simulator_agent_id__in=candidate_sim_ids, deleted=False
                ).values_list("simulator_agent_id", flat=True),
            )
            _collect_uuids(
                still_in_use_sims,
                TestExecution.no_workspace_objects.filter(
                    simulator_agent_id__in=candidate_sim_ids, deleted=False
                ).values_list("simulator_agent_id", flat=True),
            )
            owned_sim_ids = candidate_sim_ids - still_in_use_sims
            if owned_sim_ids:
                SimulatorAgent.no_workspace_objects.filter(
                    id__in=owned_sim_ids,
                    organization_id=job.organization_id,
                    deleted=False,
                ).update(deleted=True, deleted_at=now, updated_at=now)

        binding_digest, binding_agent_version_id = _release_composition_binding(job)
        if binding_agent_version_id is not None:
            candidate_agent_version_ids.add(binding_agent_version_id)
        if binding_digest is not None:
            binding_still_used = (
                HostedHarnessJob.no_workspace_objects.filter(
                    organization_id=job.organization_id,
                    environment__isnull=True,
                    deleted=False,
                    **{_BINDING_DIGEST_LOOKUP: binding_digest},
                )
                .exclude(id=job.id)
                .exists()
            )
            if not binding_still_used:
                HarnessAgentBinding.no_workspace_objects.filter(
                    organization_id=job.organization_id,
                    digest=binding_digest,
                    deleted=False,
                ).update(deleted=True, deleted_at=now, updated_at=now)

        if candidate_agent_version_ids:
            spec_version_ids = set(
                HostedAgentSpec.no_workspace_objects.filter(
                    agent_version_id__in=candidate_agent_version_ids,
                    agent_version__organization_id=job.organization_id,
                    deleted=False,
                ).values_list("agent_version_id", flat=True)
            )
            if spec_version_ids:
                still_used_versions: set[uuid.UUID] = set()
                _collect_uuids(
                    still_used_versions,
                    RunTest.no_workspace_objects.filter(
                        agent_version_id__in=spec_version_ids, deleted=False
                    ).values_list("agent_version_id", flat=True),
                )
                still_used_versions.update(
                    HarnessAgentBinding.no_workspace_objects.filter(
                        agent_version_id__in=spec_version_ids, deleted=False
                    ).values_list("agent_version_id", flat=True)
                )
                other_live_envs = HostedHarnessJob.no_workspace_objects.filter(
                    organization_id=job.organization_id,
                    environment__isnull=True,
                    deleted=False,
                ).exclude(id=job.id)
                _collect_uuids(
                    still_used_versions,
                    other_live_envs.filter(
                        agent_version_id__in=spec_version_ids
                    ).values_list("agent_version_id", flat=True),
                )
                str_version_ids = [str(ver_id) for ver_id in spec_version_ids]
                bound_envs = other_live_envs.filter(
                    **{f"{_BINDING_VERSION_LOOKUP}__in": str_version_ids}
                )
                for raw_ver_id in bound_envs.values_list(
                    _BINDING_VERSION_LOOKUP, flat=True
                ):
                    parsed = _parse_uuid(raw_ver_id)
                    if parsed is not None:
                        still_used_versions.add(parsed)
                owned_spec_version_ids = spec_version_ids - still_used_versions
                if owned_spec_version_ids:
                    HostedAgentSpec.no_workspace_objects.filter(
                        agent_version_id__in=owned_spec_version_ids, deleted=False
                    ).update(deleted=True, deleted_at=now, updated_at=now)


def finish_deferred_delete(job: HostedHarnessJob) -> list[str]:
    """Hide a job its owner deleted while it ran, now that the run is over.

    Returns the fields set, for the caller's ``update_fields``.
    """
    if job.cancel_reason != DELETE_CANCEL_REASON or job.deleted:
        return []
    from simulate.services.harness_build_checkpoint import (
        clear_build_checkpoint_on_commit,
    )

    job.deleted = True
    job.deleted_at = timezone.now()
    checkpoint_fields = clear_build_checkpoint_on_commit(job)
    _hide_run_test(job)
    return ["deleted", "deleted_at", *checkpoint_fields]


def validate_cancellation_reason(reason: str) -> None:
    # Both job.cancel_reason and attempt.terminal_reason are varchar(32).
    # Keep operator explanations out of these machine-readable fields.
    if not isinstance(reason, str) or reason not in {
        "user_canceled",
        "ttl_exceeded",
        DELETE_CANCEL_REASON,
        "fix_ended",
        FIX_SIBLING_CANCEL_REASON,
        SUPERSEDED_MOVE_CANCEL_REASON,
        CHECK_TIMED_OUT_CANCEL_REASON,
        RL_KEY_REVOKED_CANCEL_REASON,
        RL_UNLOCKED_CANCEL_REASON,
        RL_TRAINER_CANCELLED_REASON,
        RL_POLICY_NOT_ROUTED_REASON,
        RL_TRAINER_UNREACHABLE_REASON,
        "design_discarded",
        RUN_CREDIT_LIMIT_CANCEL_REASON,
    }:
        raise HostedHarnessError(
            "invalid_cancellation_reason",
            "Unsupported cancellation reason",
            status_code=400,
        )


def _record_stop_and_refresh_live_view(locked: HostedHarnessJob, reason: str) -> None:
    """With live view on: record the stop, drop the cached live snapshot, and clear
    the run's listen URLs once the stop commits."""
    from simulate.services.live_view_flag import live_view_enabled

    if not live_view_enabled(org=getattr(locked, "organization_id", None)):
        return
    from simulate.selectors.live_run import invalidate_live_run_snapshot
    from simulate.services.harness_cancel import record_stop_request
    from simulate.services.live_listen_cache import clear_job_listen_urls

    record_stop_request(
        locked,
        requested_at=locked.cancel_requested_at or timezone.now(),
        cancel_reason=locked.cancel_reason or reason,
    )
    invalidate_live_run_snapshot(locked.test_execution_id)
    transaction.on_commit(partial(clear_job_listen_urls, locked), robust=True)


def ensure_live_stop_record(job: HostedHarnessJob) -> None:
    """Keep the live view's stop record in step with the job, only with live view on."""
    from simulate.services.live_view_flag import live_view_enabled

    if not live_view_enabled(org=getattr(job, "organization_id", None)):
        return
    from simulate.services.harness_cancel import ensure_active_stop_record

    ensure_active_stop_record(job)


class CancellationOutdated(Exception):
    """What a cancel was asked for no longer holds of the job: nothing was canceled.
    ``job`` is the job as it was found under its lock."""

    def __init__(self, job: HostedHarnessJob) -> None:
        super().__init__(f"the cancel no longer applies to job {job.id}")
        self.job = job


def request_cancellation(
    job: HostedHarnessJob,
    reason: str,
    *,
    unless: Callable[[HostedHarnessJob], bool] | None = None,
) -> HostedHarnessJob:
    """Record a Stop on the job. ``unless`` is asked of the locked job first, for a
    caller that decided to cancel from an earlier read of it: when it holds, nothing is
    written and CancellationOutdated is raised."""
    validate_cancellation_reason(reason)
    removed_parked_key: str | None = None
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if unless is not None and unless(locked):
            raise CancellationOutdated(locked)
        if locked.state in {
            HostedHarnessJob.State.COMPLETED,
            HostedHarnessJob.State.FAILED,
            HostedHarnessJob.State.CANCELED,
        }:
            return locked
        if (
            locked.state == HostedHarnessJob.State.CLEANING_UP
            and locked.cancel_requested_at is not None
        ):
            if (
                reason == DELETE_CANCEL_REASON
                and locked.cancel_reason != DELETE_CANCEL_REASON
            ):
                locked.cancel_reason = DELETE_CANCEL_REASON
                locked.save(update_fields=["cancel_reason", "updated_at"])
            ensure_live_stop_record(locked)
            return locked
        from simulate.services.harness_design_review import close_open_review
        from simulate.services.harness_held_builds import is_held

        closed_review = close_open_review(locked)
        if closed_review:
            _close_build_source_review(locked)
        if is_held(locked):
            # A held build has no sandbox or workflow to stop: it ends here.
            now = timezone.now()
            locked.cancel_requested_at = now
            locked.cancel_reason = reason
            locked.state = HostedHarnessJob.State.CANCELED
            locked.current_stage = HostedHarnessJob.State.CANCELED
            locked.terminal_at = now
            locked.save(
                update_fields=[
                    "cancel_requested_at",
                    "cancel_reason",
                    "state",
                    "current_stage",
                    "terminal_at",
                    "updated_at",
                    *(["payload"] if closed_review else []),
                ]
            )
            schedule_job_sandbox_key_retirement(locked.id)
            _record_stop_and_refresh_live_view(locked, reason)
            return locked
        cleared_parked = False
        canceled_parked = False
        if locked.state == HostedHarnessJob.State.PARKED:
            from simulate.models import HostedHarnessConversation
            from simulate.services.harness_build_retry import (
                _parked_attempt_stopping,
                is_build_parked,
            )

            now = timezone.now()
            metadata = dict((locked.payload or {}).get("metadata") or {})
            parked_info = metadata.get("build_parked")
            if is_build_parked(locked) and _parked_attempt_stopping(locked):
                # The parked attempt's sandbox is still being deleted: clear the parked
                # marker, mark that attempt canceled so record_cleanup settles CANCELED
                # instead of FAILED/authoring_snapshot_missing, and follow CLEANING_UP.
                metadata.pop("build_parked", None)
                locked.payload = {**(locked.payload or {}), "metadata": metadata}
                cleared_parked = True
                parked_attempt_num = (
                    parked_info.get("attempt_number", locked.current_attempt_number)
                    if isinstance(parked_info, Mapping)
                    else locked.current_attempt_number
                )
                HostedHarnessAttempt.no_workspace_objects.filter(
                    job_id=locked.id,
                    attempt_number=parked_attempt_num,
                    cleanup_verified_at__isnull=True,
                ).update(
                    terminal_stage="canceled",
                    terminal_failure=None,
                    updated_at=now,
                )
                HostedHarnessConversation.no_workspace_objects.filter(
                    job=locked
                ).update(
                    blocking_input=None,
                    state=HostedHarnessConversation.State.COLD,
                    updated_at=now,
                )
            else:
                # A parked copy or build with no live sandbox ends immediately here.
                parked = metadata.get("customization_parked")
                if isinstance(parked, dict) and parked.get("object_key"):
                    removed_parked_key = str(parked["object_key"])
                    metadata.pop("customization_parked", None)
                    locked.payload = {**(locked.payload or {}), "metadata": metadata}
                    cleared_parked = True
                locked.cancel_requested_at = now
                locked.cancel_reason = reason
                locked.state = HostedHarnessJob.State.CANCELED
                locked.current_stage = HostedHarnessJob.State.CANCELED
                locked.terminal_at = now
                if "build_parked" in metadata:
                    metadata.pop("build_parked", None)
                    locked.payload = {**(locked.payload or {}), "metadata": metadata}
                    cleared_parked = True
                locked.save(
                    update_fields=[
                        "cancel_requested_at",
                        "cancel_reason",
                        "state",
                        "current_stage",
                        "terminal_at",
                        "updated_at",
                        *(["payload"] if (closed_review or cleared_parked) else []),
                    ]
                )
                schedule_job_sandbox_key_retirement(locked.id)
                HostedHarnessConversation.no_workspace_objects.filter(
                    job=locked
                ).update(
                    blocking_input=None,
                    state=HostedHarnessConversation.State.COLD,
                    updated_at=now,
                )
                canceled_parked = True
        if (
            not canceled_parked
            and locked.state == HostedHarnessJob.State.WAITING_FOR_CAPACITY
        ):
            from simulate.models import SandboxSlot
            from simulate.services.sandbox_admission import (
                acquire_admission_advisory_lock,
            )

            acquire_admission_advisory_lock()
            latest_attempt = (
                HostedHarnessAttempt.no_workspace_objects.filter(
                    job=locked, attempt_number=locked.current_attempt_number
                ).first()
                if locked.current_attempt_number
                else None
            )
            no_uncleaned_attempt = (
                latest_attempt is None or latest_attempt.cleanup_verified_at is not None
            )
            has_live_slot = SandboxSlot.no_workspace_objects.filter(
                kind=SandboxSlot.Kind.HOSTED_JOB,
                owner_id=str(locked.id),
                state__in=(SandboxSlot.State.ACQUIRING, SandboxSlot.State.ACTIVE),
            ).exists()
            if no_uncleaned_attempt and not has_live_slot:
                now = timezone.now()
                SandboxSlot.no_workspace_objects.filter(
                    kind=SandboxSlot.Kind.HOSTED_JOB,
                    owner_id=str(locked.id),
                    state=SandboxSlot.State.WAITING,
                ).update(
                    state=SandboxSlot.State.RELEASED,
                    released_at=now,
                    release_reason="canceled",
                    updated_at=now,
                )
                # The cancel ends this attempt: a lapsed lease row must not carry
                # its place into a retry of the same job.
                from simulate.services.sandbox_admission import (
                    fence_lapsed_hosted_job_slots,
                )

                fence_lapsed_hosted_job_slots(locked.id, reason="canceled")
                locked.cancel_requested_at = now
                locked.cancel_reason = reason
                locked.state = HostedHarnessJob.State.CANCELED
                locked.current_stage = HostedHarnessJob.State.CANCELED
                locked.terminal_at = now
                locked.cancel_confirmed_at = now
                locked.cancel_confirmed_by = (
                    HostedHarnessJob.CancelConfirmation.SANDBOX_ABSENT
                )
                hidden_fields = finish_deferred_delete(locked)
                locked.save(
                    update_fields=[
                        "cancel_requested_at",
                        "cancel_reason",
                        "state",
                        "current_stage",
                        "terminal_at",
                        "cancel_confirmed_at",
                        "cancel_confirmed_by",
                        "updated_at",
                        *hidden_fields,
                        *(["payload"] if closed_review else []),
                    ]
                )
                schedule_job_sandbox_key_retirement(locked.id)
                project_terminal_job_onto_run(locked, now)
                _record_stop_and_refresh_live_view(locked, reason)
                return locked
        if not canceled_parked:
            locked.cancel_requested_at = timezone.now()
            # Once a delete has claimed the job, later cancellations (such as an Epoch
            # closing its open check runs) must not clear DELETE_CANCEL_REASON or
            # finish_deferred_delete will skip hiding the finished child.
            if locked.cancel_reason != DELETE_CANCEL_REASON:
                locked.cancel_reason = reason
            locked.cancel_confirmed_at = None
            locked.cancel_confirmed_by = ""
            locked.state = HostedHarnessJob.State.CLEANING_UP
            # State and stage are both part of the public read model. Leaving the
            # previous authoring stage here makes a successful cancel request look
            # like it did nothing until remote sandbox cleanup finishes.
            locked.current_stage = HostedHarnessJob.State.CLEANING_UP
            locked.save(
                update_fields=[
                    "cancel_requested_at",
                    "cancel_reason",
                    "cancel_confirmed_at",
                    "cancel_confirmed_by",
                    "state",
                    "current_stage",
                    "updated_at",
                    *(["payload"] if (closed_review or cleared_parked) else []),
                ]
            )
        _record_stop_and_refresh_live_view(locked, reason)
    if removed_parked_key:
        from simulate.services import harness_releases

        harness_releases._remove(removed_parked_key)
    return locked


def _is_bare_uuid(value: str) -> bool:
    """Return True when *value* looks like a bare UUID (no surrounding text)."""
    try:
        uuid.UUID(value)
        return True
    except (ValueError, AttributeError):
        return False


def _derive_name_from_job(job: HostedHarnessJob) -> str:
    """Derive a human-readable run name from the job when the guest sends a UUID."""
    source = (job.payload or {}).get("source", {})
    repo = source.get("repository", "") if isinstance(source, dict) else ""
    if repo and "/" in repo:
        return repo.rsplit("/", 1)[-1]
    if repo:
        return repo
    return f"simulation-{str(job.id)[:8]}"


def _derive_agent_name_from_job(job: HostedHarnessJob) -> str:
    """Derive an agent name from the job's contract stage output."""
    for output in job.stage_outputs or []:
        if not isinstance(output, dict) or output.get("kind") != "contract":
            continue
        data = output.get("data")
        if not isinstance(data, dict):
            continue
        agent = str(data.get("agent") or "").strip()
        if agent:
            return agent.replace("_", " ").replace("-", " ").title()[:200]
        one_liner = str(data.get("one_liner") or "").strip()
        if one_liner:
            # Use the first few words of the one-liner
            return one_liner[:100]
    return _derive_name_from_job(job)


@contextmanager
def lock_job_for_payload_update(job: HostedHarnessJob) -> Iterator[None]:
    """Merge changes into the current payload, not a snapshot from before the lock."""
    with transaction.atomic():
        job.refresh_from_db(
            from_queryset=HostedHarnessJob._base_manager.select_for_update()
        )
        yield


@primary_required
def provision_scenarios(
    attempt: HostedHarnessAttempt, payload: dict[str, Any]
) -> dict[str, Any]:
    from simulate.services.hosted_harness_ingestion import lock_current_attempt

    with transaction.atomic():
        current = lock_current_attempt(attempt)
        error = _check_subfolder_echo(current, payload)
    if error is not None:
        raise error
    with transaction.atomic():
        current = lock_current_attempt(attempt)
        return provision_job_scenarios(current.job, payload)


def provision_job_scenarios(
    job: HostedHarnessJob, payload: dict[str, Any]
) -> dict[str, Any]:
    # Enforce exactly scenario_count unique personas.
    persona_keys = [p["scenario_key"] for p in payload["personas"]]
    if len(persona_keys) != len(set(persona_keys)):
        raise HostedHarnessError(
            "scenario_key_duplicate",
            "persona scenario_key values must be unique",
            status_code=400,
        )
    if (
        len(persona_keys) != job.scenario_count
        and job.environment_id is None
        and job.test_execution_id is None
    ):
        # A build holds what its harness built; the count it was asked for was the starting brief.
        with lock_job_for_payload_update(job):
            if job.environment_id is None and job.test_execution_id is None:
                job.scenario_count = len(persona_keys)
                job.payload["scenario_count"] = job.scenario_count
                job.save(update_fields=["scenario_count", "payload", "updated_at"])
    if len(persona_keys) != job.scenario_count:
        raise HostedHarnessError(
            "scenario_count_mismatch",
            f"expected exactly {job.scenario_count} personas, got {len(persona_keys)}",
            status_code=400,
        )
    if job.run_test_id:
        registrations = list(
            HostedHarnessScenario.no_workspace_objects.filter(job=job).order_by(
                "created_at"
            )
        )
        existing_keys = [item.scenario_key for item in registrations]
        existing_set = set(existing_keys)
        requested_keys = [persona["scenario_key"] for persona in payload["personas"]]
        requested_set = set(requested_keys)
        if requested_set == existing_set:
            return _provision_response(job, registrations)
        # A chat "add scenarios" follow-up seals the existing set PLUS new personas. Dropping
        # an existing scenario is a real conflict, not an extension.
        if not existing_set.issubset(requested_set):
            raise HostedHarnessError(
                "scenario_registration_conflict",
                "the job already has a different sealed scenario registration",
                status_code=409,
            )
        new_personas = [
            persona
            for persona in payload["personas"]
            if persona["scenario_key"] not in existing_set
        ]
        shared_scenario, appended = append_alk_sim_scenarios(
            job.run_test,
            [
                {key: value for key, value in persona.items() if key != "scenario_key"}
                for persona in new_personas
            ],
        )
        if shared_scenario is not None:
            bindings = [(shared_scenario, row) for row in appended]
        else:
            # Compatibility for a job provisioned with the former one-row,
            # one-scenario layout before this deployment.
            bindings = [(scenario, None) for scenario in appended]
        with transaction.atomic():
            for persona, (scenario, row) in zip(new_personas, bindings, strict=True):
                registrations.append(
                    # A key an amend dropped comes back as its own row, not a duplicate.
                    HostedHarnessScenario.all_objects.update_or_create(
                        job=job,
                        scenario_key=persona["scenario_key"],
                        defaults={
                            "scenario": scenario,
                            "dataset_row": row,
                            "deleted": False,
                            "deleted_at": None,
                        },
                    )[0]
                )
        return _provision_response(job, registrations)

    personas = [
        {key: value for key, value in persona.items() if key != "scenario_key"}
        for persona in payload["personas"]
    ]
    try:
        # Older hosted guests did not include ``modality`` in the scenario
        # provision request.  The authoring contract is already persisted on
        # the job before scenario registration, so use it as the authoritative
        # fallback instead of silently defaulting every hosted run to text.
        # Misclassifying a LiveKit run here makes completed voice calls render
        # through the chat schema and effectively disappear from call-details.
        modality = _resolve_scenario_modality(job, payload)
        from simulate.services.harness_agent_versions import (
            CONNECTED_OWNER,
            agent_definition_owner,
        )

        bound_id = payload.get("agent_definition_id")
        bound_definition = None
        explicit_connector_override = False
        owner = agent_definition_owner(job)
        if owner in ("environment", CONNECTED_OWNER):
            # Passed on, never put in the guest's request: it stays unbound there.
            guest_id = bound_id
            if owner == "environment":
                bound_id, modality = _environment_definition_for(job, modality)
            else:
                definition = _bound_definition(job)
                bound_id = str(definition.id) if definition is not None else None
                if definition is not None:
                    explicit_connector_override = _connected_agent_type(
                        job, definition, modality
                    )
                    bound_definition = definition
            if guest_id and str(guest_id) != str(bound_id):
                logger.info(
                    "harness_agent_not_bound",
                    job_id=str(job.id),
                    reason="guest_id_ignored",
                )
        # Defense: when the guest sends a bare UUID as the run name
        # (older guests use job.run_id), derive something readable.
        run_name = payload["name"]
        if _is_bare_uuid(run_name):
            run_name = _derive_name_from_job(job)
        incoming_agent_name = payload.get("agent_name")
        if not incoming_agent_name or incoming_agent_name == "alk-sdk-agent":
            incoming_agent_name = _derive_agent_name_from_job(job)
        run_test, scenarios, agent_definition = provision_alk_sim_run_test(
            job.organization,
            workspace=job.workspace,
            name=run_name,
            personas=personas,
            agent_definition_id=bound_id,
            agent_definition=bound_definition,
            agent_name=incoming_agent_name,
            description=payload.get("description", ""),
            modality=modality,
        )
    except ALKSimulateIngestionError as exc:
        raise HostedHarnessError("scenario_provision_failed", str(exc)) from exc
    if len(scenarios) != 1 or not scenarios[0].dataset_id:
        raise HostedHarnessError(
            "scenario_provision_count_mismatch",
            "scenario provisioning did not create one dataset-backed suite",
            status_code=500,
            retryable=True,
        )
    dataset_rows = list(
        scenarios[0].dataset.row_set.filter(deleted=False).order_by("order", "id")
    )
    if len(dataset_rows) != len(payload["personas"]):
        raise HostedHarnessError(
            "scenario_provision_count_mismatch",
            "scenario dataset row count did not preserve the requested cardinality",
            status_code=500,
            retryable=True,
        )
    with transaction.atomic():
        locked_qs = HostedHarnessJob.no_workspace_objects.select_for_update()
        if owner != CONNECTED_OWNER:
            locked_qs = locked_qs.defer("payload")
        locked = locked_qs.get(id=job.id)
        existing_registrations = list(
            HostedHarnessScenario.no_workspace_objects.select_for_update()
            .filter(job=locked)
            .order_by("created_at")
        )
        requested_keys = [persona["scenario_key"] for persona in payload["personas"]]
        existing_by_key = {
            registration.scenario_key: registration
            for registration in existing_registrations
        }
        if locked.run_test_id:
            if set(existing_by_key) == set(requested_keys):
                # A concurrent request already provisioned this suite; return it.
                return _provision_response(locked, existing_registrations)
            raise HostedHarnessError(
                "scenario_registration_conflict",
                "another attempt registered scenarios first",
                status_code=409,
            )
        locked.run_test = run_test
        locked.content_updated_at = timezone.now()
        locked_update_fields = ["run_test", "content_updated_at", "updated_at"]
        if owner == CONNECTED_OWNER:
            locked_payload = dict(locked.payload or {})
            locked_meta = dict(locked_payload.get("metadata") or {})
            if explicit_connector_override:
                locked_meta["connected_agent_explicit_connector_override"] = True
                locked_payload["metadata"] = locked_meta
                locked.payload = locked_payload
                locked_update_fields.append("payload")
            elif (
                locked_meta.pop("connected_agent_explicit_connector_override", None)
                is not None
            ):
                locked_payload["metadata"] = locked_meta
                locked.payload = locked_payload
                locked_update_fields.append("payload")
        locked.save(update_fields=locked_update_fields)
        if existing_registrations:
            # Rows indexed for scenarios the final suite dropped are hidden, not fatal.
            requested = set(requested_keys)
            stale = [
                registration
                for key, registration in existing_by_key.items()
                if key not in requested
            ]
            if any(row.scenario_id or row.call_execution_id for row in stale):
                raise HostedHarnessError(
                    "scenario_registration_conflict",
                    "the indexed authored suite differs from the provision request",
                    status_code=409,
                )
            bound_at = timezone.now()
            for row in stale:
                row.deleted, row.deleted_at, row.updated_at = True, bound_at, bound_at
            HostedHarnessScenario.all_objects.bulk_update(
                stale, ["deleted", "deleted_at", "updated_at"]
            )
            hidden = {
                row.scenario_key: row
                for row in HostedHarnessScenario.all_objects.filter(
                    job=locked,
                    deleted=True,
                    scenario_key__in=requested - set(existing_by_key),
                )
            }
            registrations = []
            for persona, row in zip(payload["personas"], dataset_rows, strict=True):
                key = persona["scenario_key"]
                registration = existing_by_key.get(key) or hidden.get(key)
                if registration is None:
                    registration = HostedHarnessScenario.no_workspace_objects.create(
                        job=locked, scenario_key=key
                    )
                registration.deleted, registration.deleted_at = False, None
                registration.scenario = scenarios[0]
                registration.dataset_row = row
                registration.updated_at = bound_at
                registrations.append(registration)
            HostedHarnessScenario.all_objects.bulk_update(
                registrations,
                ["deleted", "deleted_at", "scenario", "dataset_row", "updated_at"],
            )
        else:
            registrations = [
                HostedHarnessScenario.no_workspace_objects.create(
                    job=locked,
                    scenario_key=persona["scenario_key"],
                    scenario=scenarios[0],
                    dataset_row=row,
                )
                for persona, row in zip(payload["personas"], dataset_rows, strict=True)
            ]
        _record_target_agent_facts(locked, agent_definition, payload)
        stored = _store_authored_agent(locked, agent_definition, payload)
        _turn_on_observability(locked, agent_definition, payload, stored)
        from simulate.services.harness_agent_versions import fill_agent_pin

        if fill_agent_pin(locked):
            locked.save(update_fields=["agent_version", "updated_at"])
        _select_platform_evals(locked, run_test, payload, modality)
    return _provision_response(locked, registrations)


def _bound_definition(job: HostedHarnessJob):
    """The live agent of the environment's pinned version, in the job's scope."""
    from simulate.models import AgentDefinition, AgentVersion
    from simulate.services.voice_binding import workspace_scope_q

    definition_id = (
        AgentVersion._base_manager.filter(id=job.agent_version_id)
        .values_list("agent_definition_id", flat=True)
        .first()
        if job.agent_version_id
        else None
    )
    if not definition_id:
        return None
    return AgentDefinition.no_workspace_objects.filter(
        workspace_scope_q(job.workspace, job.organization_id),
        id=definition_id,
        organization_id=job.organization_id,
        deleted=False,
    ).first()


def _authored_modality(job: HostedHarnessJob) -> str | None:
    """The modality the job's code was authored as (its contract stage), or None."""
    for output in job.stage_outputs or []:
        if not isinstance(output, dict) or output.get("kind") != "contract":
            continue
        data = output.get("data")
        if not isinstance(data, dict):
            continue
        authored = str(data.get("modality") or "").lower()
        if authored in {"text", "voice"}:
            return authored
    return None


_EXPLICIT_CONNECTOR_MODALITIES: dict[str, str] = {
    "vapi": "voice",
    "retell": "voice",
    "phone": "voice",
    "livekit": "voice",
    "retell_chat": "text",
    "http": "text",
    "chat_endpoint": "text",
    "cua_endpoint": "text",
    "mcp_client": "text",
}


def _connected_agent_type(
    job: HostedHarnessJob, definition: Any, modality: str
) -> bool:
    """A connected agent runs only calls of its own type. A connected code agent
    whose run selects an explicit connector may provision for that connector's
    modality without mutating its stored ``agent_type``; a repository agent
    whose type is not fixed takes the type its code was authored as; otherwise
    a run of another type is refused here, saying why.

    Returns ``True`` when the explicit-connector allowance was taken so receipt
    ingestion preserves the agent's stored ``agent_type`` instead of promoting it.
    """
    from simulate.models import AgentDefinition
    from simulate.services.harness_agent_versions import align_repo_agent_type

    Types = AgentDefinition.AgentTypeChoices
    wanted = Types.VOICE if modality == "voice" else Types.TEXT
    if definition.agent_type == wanted:
        return False
    if _authored_modality(job) == modality and align_repo_agent_type(
        definition.id, modality
    ):
        definition.agent_type = wanted
        return False
    payload = job.payload or {}
    connector = str((payload.get("agent") or {}).get("connector") or "").strip().lower()
    resolved_from_auto = bool(
        (payload.get("metadata") or {}).get("connector_resolved_from_auto")
    )
    if (
        not getattr(definition, "provider", None)
        and not resolved_from_auto
        and _EXPLICIT_CONNECTOR_MODALITIES.get(connector) == modality
    ):
        return True
    current = "voice" if definition.agent_type == Types.VOICE else "chat"
    wanted_name = "voice" if modality == "voice" else "chat"
    advice = (
        f" Build the environment from a {wanted_name} agent."
        if getattr(definition, "provider", None)
        else " An agent's type is fixed once a document of the other type is stored"
        " for it or it has run calls. Connect the code as a new agent and build from"
        " it."
    )
    logger.info(
        "harness_agent_modality_refused",
        job_id=str(job.id),
        definition_id=str(definition.id),
        agent_type=str(definition.agent_type),
        modality=modality,
    )
    raise HostedHarnessError(
        "scenario_provision_failed",
        f"This environment's agent is a {current} agent, so it can't run"
        f" {wanted_name} calls.{advice}",
    )


def _environment_definition_for(
    job: HostedHarnessJob, modality: str
) -> tuple[str | None, str]:
    """The agent made with the environment, and the modality its connector runs: an
    ``auto`` agent takes the authored modality, a known connector keeps its own."""
    from simulate.models import AgentDefinition

    definition = _bound_definition(job)
    if definition is None:
        logger.info(
            "harness_agent_not_bound",
            job_id=str(job.id),
            reason="environment_definition_missing",
        )
        return None, modality
    from simulate.serializers.harness_job import PROVIDER_TARGET_CONNECTORS
    from simulate.services.harness_agent_versions import (
        _connector_agent_type,
        agent_type_fixed,
        set_agent_type,
    )

    connector = str((job.payload.get("agent") or {}).get("connector") or "")
    Types = AgentDefinition.AgentTypeChoices
    runs = modality
    if connector in PROVIDER_TARGET_CONNECTORS:
        runs = "text" if _connector_agent_type(connector) == Types.TEXT else "voice"
        if modality != runs:
            logger.info(
                "harness_modality_overridden",
                job_id=str(job.id),
                from_modality=modality,
                to_modality=runs,
            )
    wanted = Types.VOICE if runs == "voice" else Types.TEXT
    if definition.agent_type != wanted and (
        connector not in PROVIDER_TARGET_CONNECTORS or not definition.provider
    ):
        previous = None
        with transaction.atomic():
            locked = (
                AgentDefinition.no_workspace_objects.select_for_update()
                .filter(id=definition.id, deleted=False)
                .only("id", "agent_type", "provider")
                .first()
            )
            if (
                locked is not None
                and locked.agent_type != wanted
                and (connector not in PROVIDER_TARGET_CONNECTORS or not locked.provider)
                and not agent_type_fixed(locked.id, wanted)
            ):
                previous = locked.agent_type
                set_agent_type(locked.id, wanted)
        if previous is not None:
            logger.info(
                "harness_agent_type_aligned",
                job_id=str(job.id),
                definition_id=str(definition.id),
                from_type=previous,
                to_type=wanted,
            )
    return str(definition.id), runs


def _target_agent_prompt(job: HostedHarnessJob, payload: dict[str, Any]) -> str:
    """Resolve target instructions without reducing an Others prompt."""
    agent = job.payload.get("agent") or {}
    # "Others" is configured from a user-supplied system prompt, and our hosted agent carries
    # its instructions. Keep that complete prompt as the agent definition's source of truth:
    # the hosted guest's ``agent_prompt`` may only be the short contract excerpt used during
    # authoring and must not replace it.
    configured_key = {
        "phone": "target_system_prompt",
        "livekit": "target_system_prompt",
        "hosted_agent": "instructions",
    }.get(str(agent.get("connector") or ""))
    if configured_key:
        configured = str((agent.get("config") or {}).get(configured_key) or "").strip()
        if configured:
            return configured
    supplied = str(payload.get("agent_prompt") or "").strip()
    if supplied:
        return supplied
    return str(authored_contract_data(job).get("system_prompt_excerpt") or "").strip()


def stage_output_data(
    job: HostedHarnessJob, kind: str, outputs: list[Any] | None = None
) -> dict[str, Any] | None:
    """Return the ``data`` dict for the stage output of ``kind``, or ``None`` if absent.

    ``outputs`` is a list the caller already holds; the job's own column is read
    only when it is not given.
    """
    if outputs is None:
        outputs = getattr(job, "stage_outputs", None)
    for output in outputs or []:
        if not isinstance(output, dict) or output.get("kind") != kind:
            continue
        data = output.get("data")
        if isinstance(data, dict):
            return data
    return None


def authored_contract_data(
    job: HostedHarnessJob, outputs: list[Any] | None = None
) -> dict[str, Any]:
    """The authored contract body, or empty before the contract stage has landed.

    ``outputs`` is a list of stage outputs the caller already holds, so a read
    through a bounded preview does not load the job's full column.
    """
    return stage_output_data(job, "contract", outputs) or {}


def _record_target_agent_facts(
    job: HostedHarnessJob, agent_definition, payload: dict[str, Any]
) -> None:
    """Record the target agent's prompt and identity where the platform already looks.

    `agent_prompt` in an eval mapping resolves from the agent version's configuration snapshot,
    and that snapshot takes its ``description`` from the agent definition, so the definition's
    description is the platform's own home for an agent's instructions. Without a version row
    there is nothing for the mapping to read and nothing for the UI to show.

    An agent made with the environment gets the columns only, never a new version;
    one shared by environments only has its blanks filled.
    """
    from simulate.services.harness_agent_versions import (
        _shared_key,
        agent_definition_owner,
        resnapshot_version,
    )

    owner = agent_definition_owner(job)
    if owner == "connected":
        return
    if owner == "environment":
        _copy_target_facts(
            job,
            agent_definition,
            payload,
            fill_only=_shared_key(job.payload) is not None,
        )
        if job.agent_version_id:
            resnapshot_version(job.agent_version_id, agent_definition.id)
        return
    prompt, changed = _copy_target_facts(job, agent_definition, payload)
    # Any changed fact gets a version, so the newest one's snapshot matches.
    if prompt and (agent_definition.latest_version is None or changed):
        from simulate.models import AgentDefinition
        from simulate.services.harness_agent_versions import next_version_number

        AgentDefinition.no_workspace_objects.select_for_update().filter(
            id=agent_definition.id
        ).first()
        agent_definition.create_version(
            description=prompt,
            commit_message="hosted harness target agent prompt",
            status="active",
            version_number=next_version_number(agent_definition.id),
        )


def _copy_target_facts(
    job: HostedHarnessJob,
    agent_definition,
    payload: dict[str, Any],
    *,
    fill_only: bool = False,
) -> tuple[str, list[str]]:
    """Copy the target's prompt and identity onto its agent; with ``fill_only`` only
    into columns still blank. Returns the prompt and the columns changed."""
    changed: list[str] = []
    prompt = _target_agent_prompt(job, payload)
    if (
        prompt
        and agent_definition.description != prompt
        and not (fill_only and agent_definition.description)
    ):
        agent_definition.description = prompt
        changed.append("description")
    # model and language are left alone: the contract carries neither.
    from simulate.serializers.harness_job import PROVIDER_TARGET_CONNECTORS
    from simulate.services.harness_agent_versions import (
        connector_provider,
        target_identity,
    )

    connector = str((job.payload.get("agent") or {}).get("connector") or "").lower()
    if connector in PROVIDER_TARGET_CONNECTORS and not agent_definition.provider:
        agent_definition.provider = connector_provider(connector)
        changed.append("provider")
    authored = authored_contract_data(job)
    named = str(authored.get("agent") or "").strip()
    if named and agent_definition.agent_name == "alk-sdk-agent":
        agent_definition.agent_name = named[:255]
        changed.append("agent_name")
    # Provider-backed web voice targets are identified by different payload
    # keys, but AgentDefinition intentionally stores both in assistant_id.
    # Without copying this identity into the definition/version, authoring can
    # succeed while the later simulation-runner build has no Retell agent_id
    # or Vapi assistant_id and fails every selected call before transport.
    # The user's RL Environment selection is authoritative for inbound: the
    # explicit boolean first, then the submitted direction, then the authored guess.
    assistant_id, contact_number, inbound, target_speaks_first = target_identity(
        job.payload.get("agent") or {}, authored.get("call_direction")
    )
    if (
        assistant_id
        and agent_definition.assistant_id != assistant_id
        and not (fill_only and agent_definition.assistant_id)
    ):
        agent_definition.assistant_id = assistant_id
        changed.append("assistant_id")
    if (
        contact_number
        and agent_definition.contact_number != contact_number
        and not (fill_only and agent_definition.contact_number)
    ):
        # Phone targets arrive through the hosted job payload rather than the
        # native agent-definition form. Persist the validated destination on
        # the definition before creating its version so the hosted runner sees
        # a SIP target instead of treating it as a LiveKit-native agent.
        agent_definition.contact_number = contact_number
        changed.append("contact_number")
    if not fill_only and inbound is not None and agent_definition.inbound != inbound:
        agent_definition.inbound = inbound
        changed.append("inbound")
    if (
        target_speaks_first is not None
        and agent_definition.target_speaks_first != target_speaks_first
        and not (fill_only and agent_definition.target_speaks_first is not None)
    ):
        agent_definition.target_speaks_first = target_speaks_first
        changed.append("target_speaks_first")
    if changed:
        agent_definition.save(update_fields=[*changed, "updated_at"])
    return prompt, changed


def _store_authored_agent(
    job: HostedHarnessJob, agent_definition, payload: dict[str, Any]
) -> tuple[str | None, uuid.UUID | None]:
    sent = payload.get("agent")
    source_kind = str((job.payload.get("source") or {}).get("kind") or "")
    if (
        sent is None
        or payload.get("agent_definition_id")
        or source_kind not in ("github", "archive")
    ):
        return None, None
    agent_version_id = None
    try:
        with transaction.atomic():
            from simulate.services.harness_agent_versions import agent_pin_candidate

            # The build's frozen pin; an unpinned environment made before pins stores
            # on the version it is about to be pinned to.
            pinned = (
                frozen_build_pin(job) or job.agent_version or agent_pin_candidate(job)
            )
            version = (
                pinned
                if pinned is not None
                and pinned.agent_definition_id == agent_definition.id
                else agent_definition.latest_version
            )
            if version is None:
                version = agent_definition.create_version(
                    description="",
                    commit_message="hosted harness authored agent",
                    status="active",
                )
                AgentVersion.no_workspace_objects.filter(id=version.id).update(
                    configuration_snapshot={
                        **version.configuration_snapshot,
                        "description": "",
                    }
                )
            agent_version_id = version.id
            if not (
                isinstance(sent, dict)
                and isinstance(sent.get("agent"), dict)
                and isinstance(sent.get("sdk_version"), str)
            ):
                raise AgentStoreError("agent_invalid")
            outcome = store_agent(
                agent_version_id=version.id,
                agent=sent["agent"],
                sdk_version=sent["sdk_version"],
                replace_reading=seeded_from_reading(job)
                and not approved_with_changes(job),
            )
        transaction.on_commit(
            lambda: store_build_contract(job, agent_version_id=agent_version_id)
        )
        return outcome, agent_version_id
    except AgentStoreError as exc:
        if exc.code == "setup_outcome_already_stored":
            # The version keeps the document it was read into; a build that read
            # the agent again says nothing new about the version.
            logger.info(
                "agent_document_kept",
                job_id=str(job.id),
                agent_version_id=str(agent_version_id) if agent_version_id else None,
            )
            return "kept", agent_version_id
        logger.warning(
            "harness_agent_not_stored",
            job_id=str(job.id),
            agent_version_id=str(agent_version_id) if agent_version_id else None,
            code=exc.code,
        )
        return None, None
    except Exception as exc:
        logger.warning(
            "harness_agent_not_stored",
            job_id=str(job.id),
            agent_version_id=str(agent_version_id) if agent_version_id else None,
            code=type(exc).__name__,
        )
        return None, None


def _turn_on_observability(
    job: HostedHarnessJob,
    agent_definition,
    payload: dict[str, Any],
    stored: tuple[str | None, uuid.UUID | None],
) -> None:
    """Turn observability on for the agent just stored, when the Environment asked for it.

    A refusal never fails the provision: the reason is logged and kept on the job.
    """
    if (job.payload.get("metadata") or {}).get("observability_enabled") is not True:
        return
    details: dict[str, Any] = {}
    failure: Exception | None = None
    if payload.get("agent_definition_id"):
        code = "bound"
    elif stored[0] not in ("stored", "replaced", "kept"):
        code = "agent_not_stored"
    else:
        # The try sits outside the savepoint so its rollback runs before the handler.
        try:
            with transaction.atomic():
                row = set_agent_observability(
                    agent_definition=agent_definition,
                    enabled=True,
                    user_id=None,
                    organization=job.organization,
                    workspace=job.workspace,
                )
                if row is not None:
                    versions = AgentVersion.no_workspace_objects.filter(id=stored[1])
                    # Read under the row lock so a concurrent write is not lost.
                    snapshot = dict(
                        versions.select_for_update()
                        .values_list("configuration_snapshot", flat=True)
                        .get()
                        or {}
                    )
                    snapshot["observability_enabled"] = True
                    versions.update(configuration_snapshot=snapshot)
            return
        except ObservabilityRefused as exc:
            code = ",".join(entry.code for entry in exc.missing)
            details = refusal_body(exc)["details"]
        except Exception as exc:  # noqa: BLE001 - the provision must go on
            code = type(exc).__name__
            failure = exc
    logger.warning(
        "harness_observability_not_enabled",
        job_id=str(job.id),
        agent_definition_id=str(agent_definition.id),
        code=code,
        **({"exc_info": failure} if failure is not None else {}),
    )
    _save_observability_refusal(job, code, details)


def _save_observability_refusal(
    job: HostedHarnessJob, code: str, details: dict[str, Any]
) -> None:
    try:
        with transaction.atomic():
            payload = dict(job.payload)
            metadata = dict(payload.get("metadata") or {})
            metadata["observability_refusal"] = {"code": code, "details": details}
            payload["metadata"] = metadata
            job.payload = payload
            job.save(update_fields=["payload", "updated_at"])
    except Exception as exc:  # noqa: BLE001 - the provision must go on
        logger.error(
            "harness_observability_refusal_not_saved",
            job_id=str(job.id),
            code=type(exc).__name__,
            exc_info=True,
        )


def _select_platform_evals(
    job: HostedHarnessJob,
    run_test,
    payload: dict[str, Any],
    modality: str,
) -> None:
    """Bind the guest's chosen platform evals to this run, or only suggest them while
    suggestions are on; an unknown name is refused either way."""
    from simulate.services.harness_eval_suggestions import store_suggested_evals
    from simulate.services.harness_evals import (
        UnknownEvalSelection,
        create_selected_eval_configs,
    )

    chosen = payload.get("chosen_evals") or []
    if not chosen:
        return
    try:
        if getattr(settings, "HARNESS_EVAL_SUGGESTIONS_ENABLED", False):
            store_suggested_evals(job, run_test, list(chosen), modality)
        else:
            create_selected_eval_configs(
                run_test,
                list(chosen),
                modality,
                artifact_level=job.artifact_level,
            )
    except UnknownEvalSelection as unknown:
        raise HostedHarnessError(
            "eval_selection_unknown",
            f"eval template(s) not available to this organization: {unknown}",
            status_code=400,
        ) from unknown


def _resolve_scenario_modality(job: HostedHarnessJob, payload: dict[str, Any]) -> str:
    """Resolve text/voice without requiring a lock-step guest rollout."""
    explicit = str(payload.get("modality") or "").lower()
    if explicit in {"text", "voice"}:
        return explicit
    return _authored_modality(job) or "text"


@primary_required
@transaction.atomic
def begin_scenarios(
    attempt: HostedHarnessAttempt, payload: dict[str, Any]
) -> dict[str, Any]:
    from simulate.services.hosted_harness_ingestion import (
        _assert_current_attempt,
        lock_current_attempt,
    )

    attempt = lock_current_attempt(attempt)
    job = attempt.job
    if not job.run_test_id or str(job.run_test_id) != str(payload["run_test_id"]):
        raise HostedHarnessError(
            "run_test_mismatch", "run test is not registered", status_code=403
        )
    registrations = list(
        HostedHarnessScenario.no_workspace_objects.filter(job=job).select_related(
            "scenario", "dataset_row", "call_execution"
        )
    )
    by_key = {item.scenario_key: item for item in registrations}
    if set(payload["scenario_keys"]) != set(by_key):
        raise HostedHarnessError(
            "scenario_key_mismatch",
            "begin must name the complete sealed scenario set",
            status_code=409,
        )
    if job.test_execution_id:
        unlinked = [item for item in registrations if item.call_execution_id is None]
        if not unlinked:
            with transaction.atomic():
                execution = TestExecution.no_workspace_objects.select_for_update().get(
                    id=job.test_execution_id
                )
                if (execution.execution_metadata or {}).get(
                    RESULT_SINK_KEY
                ) != HOSTED_HARNESS_RESULT_SINK:
                    execution.execution_metadata = with_result_sink(
                        execution.execution_metadata, HOSTED_HARNESS_RESULT_SINK
                    )
                    execution.save(update_fields=["execution_metadata", "updated_at"])
            return _begin_response(job, registrations)
        # A chat "add scenarios" follow-up appends the new personas' calls to the existing
        # execution: extend its scenario set, create only the missing calls (the batch is
        # idempotent + additive), and link the new registrations. Existing calls stay.
        with transaction.atomic():
            execution = TestExecution.no_workspace_objects.select_for_update().get(
                id=job.test_execution_id
            )
            existing_ids = list(
                dict.fromkeys(str(sid) for sid in (execution.scenario_ids or []))
            )
            existing_id_set = set(existing_ids)
            added_ids = [
                str(item.scenario_id)
                for item in unlinked
                if str(item.scenario_id) not in existing_id_set
            ]
            if added_ids:
                execution.scenario_ids = existing_ids + added_ids
                execution.total_scenarios = len(execution.scenario_ids)
            # The hosted harness records this execution's call results, the
            # calls added here included.
            execution.execution_metadata = with_result_sink(
                execution.execution_metadata, HOSTED_HARNESS_RESULT_SINK
            )
            _assert_current_attempt(attempt)
            execution.save(
                update_fields=[
                    "scenario_ids",
                    "total_scenarios",
                    "execution_metadata",
                    "updated_at",
                ]
            )
        try:
            batch = create_alk_sim_call_execution_batch(execution, count=len(unlinked))
        except ALKSimulateIngestionError as exc:
            raise HostedHarnessError("scenario_begin_failed", str(exc)) from exc
        added_calls = CallExecution.no_workspace_objects.filter(
            id__in=batch.call_execution_ids
        ).select_related("scenario")
        calls_by_key = {(call.scenario_id, call.row_id): call for call in added_calls}
        with transaction.atomic():
            for item in unlinked:
                call = _call_for_registration(item, calls_by_key)
                if call is None:
                    raise HostedHarnessError(
                        "scenario_call_mapping_incomplete",
                        "extension pre-allocation did not create a call for a new scenario",
                        status_code=500,
                        retryable=True,
                    )
                item.call_execution = call
                item.save(update_fields=["call_execution", "updated_at"])
        return _begin_response(job, registrations)

    from simulate.services.harness_agent_versions import agent_definition_owner

    _assert_current_attempt(attempt)
    test_execution = create_alk_sim_test_execution(
        job.run_test,
        notify_after_commit=True,
        scenario_ids=list(dict.fromkeys(item.scenario_id for item in registrations)),
        # A shared agent's latest version may be another environment's.
        agent_version=(
            job.agent_version
            if agent_definition_owner(job) == "environment"
            else job.agent_version or unpinned_agent_version(job)
        ),
        # The hosted harness records this execution's call results.
        result_sink=HOSTED_HARNESS_RESULT_SINK,
    )
    try:
        batch = create_alk_sim_call_execution_batch(
            test_execution, count=len(registrations)
        )
    except ALKSimulateIngestionError as exc:
        raise HostedHarnessError("scenario_begin_failed", str(exc)) from exc
    calls = CallExecution.no_workspace_objects.filter(
        id__in=batch.call_execution_ids
    ).select_related("scenario")
    calls_by_key = {(call.scenario_id, call.row_id): call for call in calls}
    mapped_calls = [
        _call_for_registration(item, calls_by_key) for item in registrations
    ]
    if any(call is None for call in mapped_calls) or len(set(mapped_calls)) != len(
        registrations
    ):
        raise HostedHarnessError(
            "scenario_call_mapping_incomplete",
            "execution pre-allocation did not create exactly one call per dataset row",
            status_code=500,
            retryable=True,
        )
    with transaction.atomic():
        locked = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .defer("payload")
            .get(id=job.id)
        )
        if locked.test_execution_id and locked.test_execution_id != test_execution.id:
            raise HostedHarnessError(
                "scenario_begin_conflict",
                "another attempt began the execution first",
                status_code=409,
            )
        locked.test_execution = test_execution
        # A Stop that landed meanwhile keeps its cleaning-up (or settled) state.
        if (
            locked.state != HostedHarnessJob.State.CLEANING_UP
            and locked.state not in _TERMINAL_STATES
        ):
            locked.state = HostedHarnessJob.State.RUNNING
        locked.content_updated_at = timezone.now()
        locked.save(
            update_fields=[
                "test_execution",
                "state",
                "content_updated_at",
                "updated_at",
            ]
        )
        for registration, call in zip(registrations, mapped_calls, strict=True):
            registration.call_execution = call
            registration.save(update_fields=["call_execution", "updated_at"])
        from simulate.selectors.live_run import invalidate_live_run_snapshot

        invalidate_live_run_snapshot(locked.test_execution_id)
    return _begin_response(locked, registrations)


def record_cleanup(
    attempt_id: uuid.UUID | str,
    *,
    provider_ref: str,
    verified_absent: bool,
    retry_pending: bool = False,
    details: dict[str, Any] | None = None,
) -> HostedHarnessJob:
    from simulate.services.env_hub.certification import env_hub_job_settled
    from simulate.services.harness_build_checkpoint import build_parked
    from simulate.services.harness_build_questions import build_parked_settled
    from simulate.services.harness_releases import (
        adaptation_settled,
        customization_settled,
    )
    from simulate.services.public_benchmark_runtime.e2b_jobs import (
        benchmark_job_settled,
    )

    if not verified_absent:
        raise HostedHarnessError(
            "sandbox_cleanup_unverified",
            "provider did not verify that the sandbox is absent",
            status_code=409,
            retryable=True,
        )
    with transaction.atomic():
        # Lock job before attempt (canonical job -> attempt order matching
        # activate_attempt_capability) to prevent AB-BA deadlocks.
        job_id = HostedHarnessAttempt.no_workspace_objects.values_list(
            "job_id", flat=True
        ).get(id=attempt_id)
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job_id)
        attempt = HostedHarnessAttempt.no_workspace_objects.select_for_update(
            of=("self",)
        ).get(id=attempt_id, job_id=job.id)
        if attempt.provider_ref and attempt.provider_ref != provider_ref:
            raise HostedHarnessError(
                "provider_ref_mismatch",
                "cleanup provider reference does not match the registered lease",
                status_code=409,
            )
        if (
            attempt.cleanup_verified_at is not None
            and attempt.job.state == HostedHarnessJob.State.COMPLETED
        ):
            # Recorded again (a poll that was in flight) after the run completed. A guest
            # ending that landed since stays on the attempt's record and never demotes
            # the job, its attempt or its Run (settle_late_run_delivery).
            return attempt.job
        HostedHarnessCleanupReceipt.no_workspace_objects.get_or_create(
            attempt=attempt,
            defaults={
                "provider_ref": provider_ref,
                "verified_absent": True,
                "details": details or {},
            },
        )
        now = timezone.now()
        attempt.cleanup_verified_at = attempt.cleanup_verified_at or now
        if verified_absent and attempt.provider_ref:
            from simulate.services.sandbox_admission import release_slot_by_provider_ref

            release_slot_by_provider_ref(attempt.provider_ref, reason="deleted")
        canceled = _keep_accepted_cancel(attempt)
        if canceled:
            retry_pending = False
        if attempt.state != HostedHarnessAttempt.State.SUPERSEDED:
            attempt.state = _attempt_terminal_state(attempt)
        attempt.save(
            update_fields=[
                "cleanup_verified_at",
                "state",
                "updated_at",
                *(
                    ["terminal_stage", "terminal_reason", "terminal_failure"]
                    if canceled
                    else []
                ),
            ]
        )
        from simulate.services.harness_usage import record_sandbox_runtime
        from simulate.tasks.hosted_harness_usage import schedule_usage_seal

        record_sandbox_runtime(attempt, final=True)
        # Sealed after commit on the backend queue: the sandbox runner has no billing config.
        sealed_attempt_id = str(attempt.id)
        transaction.on_commit(lambda: schedule_usage_seal(sealed_attempt_id))
        if (
            attempt.attempt_number < job.current_attempt_number
            or job.state == HostedHarnessJob.State.QUEUED
            # Queued again, or with this attempt superseded, the job waits for its next
            # attempt under this one's number: only a Stop still ends it here.
            or (attempt_displaced(attempt, job) and job.cancel_requested_at is None)
        ):
            return job
        # An adaptation, copy, benchmark worker, or parked build job is settled from its own result, not by its sandbox's end.
        if (
            adaptation_settled(job)
            or customization_settled(job)
            or benchmark_job_settled(job)
            or env_hub_job_settled(job)
            or (build_parked(job) and job.cancel_requested_at is None)
            or (build_parked_settled(job) and job.cancel_requested_at is None)
        ):
            if hidden := finish_deferred_delete(job):
                job.save(update_fields=[*hidden, "updated_at"])
            return job
        if job.cancel_requested_at is not None:
            # The sandbox is gone. Stop wins over a retry, even if registration
            # or the launch failure was recorded after the request.
            _cancel_completion_missing_results(job, attempt)
            _settle_job(job, attempt, now)
            return job
        missing = executions_without_result(job, attempt.attempt_number)
        from simulate.selectors.run_resume import job_has_usage_refusal

        if job_has_usage_refusal(job) and missing:
            # Calls refused by a run/org usage limit are intentionally unstarted; do
            # not send the job into RETRY_WAIT just to hit the same refusal again.
            exhausted_keys = set(
                HostedHarnessReceipt.no_workspace_objects.filter(
                    job=job,
                    attempt_number=attempt.attempt_number,
                    execution__isnull=False,
                    body__failure__code="usage_exhausted",
                ).values_list("execution__execution_key", flat=True)
            )
            if exhausted_keys:
                missing = [key for key in missing if key not in exhausted_keys]
        # With every call's result in, a relaunch would only run them and charge them
        # again: the attempt ends here instead. A last result can land while the sandbox is
        # deleted, after the platform recorded its own failure; the Run is then kept as the
        # gateway keeps one, under this lock, so it does not end failed. That holds on the
        # last attempt the budget allows too, where nothing is left to retry.
        if (
            (retry_pending or _lost_by_platform(attempt))
            and missing == []
            and keep_delivered_attempt(attempt)
            and attempt.state != HostedHarnessAttempt.State.SUPERSEDED
        ):
            attempt.state = _attempt_terminal_state(attempt)
            attempt.save(update_fields=["state", "updated_at"])
        if retry_pending and missing != []:
            # Whatever ended the attempt, the retry runs only the calls it left without
            # a result, as an in-run re-run runs only its chosen calls. With no result
            # in, it runs the same calls again. A build retries whole.
            _narrow_retry_scope(job, missing)
            job.state = HostedHarnessJob.State.RETRY_WAIT
            job.save(update_fields=["state", "payload", "updated_at"])
            return job
        _settle_job(job, attempt, now)
        return job


def accepts_late_run_ending(attempt: HostedHarnessAttempt) -> bool:
    job = attempt.job
    loss = job.failure or {}
    return bool(job.environment_id) and (
        job.state == HostedHarnessJob.State.COMPLETED
        or (
            job.state == HostedHarnessJob.State.FAILED
            and loss.get("code") in PLATFORM_LOSS_CODES
            and (loss.get("details") or {}).get("set_by") != "platform"
        )
    )


def settle_late_run_delivery(
    attempt: HostedHarnessAttempt, *, guest_ending: bool = False
) -> None:
    """Reconcile evidence received under the ingestion lock after verified cleanup.

    RETRY_WAIT is decided separately at registration. A settled run needs no
    second poll (and may never get one) to see its last result or guest ending.
    """
    job = attempt.job
    if attempt.cleanup_verified_at is None or not accepts_late_run_ending(attempt):
        return
    loss = job.failure or {}
    guest_failure = guest_ending and attempt.terminal_stage in {"failed", "canceled"}
    if guest_failure and job.state == HostedHarnessJob.State.COMPLETED:
        # A completed Run may already be scored. The guest's later ending stays on the
        # attempt's record and never demotes the job or its Run.
        return
    if not guest_failure:
        if executions_without_result(job, attempt.attempt_number) != []:
            if loss and attempt.terminal_stage == "completed":
                # Remember its completed ending until the missing result lands.
                fail_lost_attempt(attempt, loss)
            return
        if not keep_delivered_attempt(attempt):
            return
    attempt.state = _attempt_terminal_state(attempt)
    attempt.save(update_fields=["state", "updated_at"])
    if job.state != HostedHarnessJob.State.COMPLETED and (job.state, job.failure) != (
        attempt.terminal_stage,
        attempt.terminal_failure,
    ):
        # A failed job the late evidence completes takes its Run along (_settle_job).
        _settle_job(job, attempt, job.terminal_at or timezone.now())


# The ending a Stop records on an attempt that completed without every result in.
STOPPED_WITH_RESULTS_MISSING = "stopped_with_results_missing"


def _cancel_completion_missing_results(
    job: HostedHarnessJob, attempt: HostedHarnessAttempt
) -> None:
    """Under a Stop, keep the guest's completed ending only when every result it was
    sent is persisted (the cancel waited for them, bounded). Otherwise the locked
    attempt is canceled with STOPPED_WITH_RESULTS_MISSING as its reason, and the Run
    ends CANCELED with the results that did arrive kept. A Stop of a job queued again
    since the attempt says nothing about it: its ending stands."""
    if (
        attempt.terminal_stage != "completed"
        or attempt_displaced(attempt, job)
        or not executions_without_result(
            job, attempt.attempt_number, platform_receipts_settle=True
        )
    ):
        return
    attempt.terminal_stage = "canceled"
    attempt.terminal_reason = STOPPED_WITH_RESULTS_MISSING
    if attempt.state != HostedHarnessAttempt.State.SUPERSEDED:
        attempt.state = _attempt_terminal_state(attempt)
    attempt.save(
        update_fields=["terminal_stage", "terminal_reason", "state", "updated_at"]
    )
    logger.warning(
        "hosted_stop_canceled_completion_with_results_missing",
        job_id=str(job.id),
        attempt_id=str(attempt.id),
    )


def _narrow_retry_scope(job: HostedHarnessJob, missing: list[str] | None) -> None:
    """Narrow a retry to the calls left without a result; the caller saves the payload."""
    scope = (job.payload.get("metadata") or {}).get(
        RERUN_EXECUTION_KEYS
    ) or HostedHarnessExecution.no_workspace_objects.filter(job=job).values_list(
        "execution_key", flat=True
    )
    if missing and len(missing) < len(scope):
        job.payload = {
            **job.payload,
            "metadata": {
                **(job.payload.get("metadata") or {}),
                RERUN_EXECUTION_KEYS: missing,
            },
        }


_TERMINAL_ATTEMPT_STATES = frozenset(
    {
        HostedHarnessAttempt.State.SUPERSEDED,
        HostedHarnessAttempt.State.COMPLETED,
        HostedHarnessAttempt.State.FAILED,
        HostedHarnessAttempt.State.CANCELED,
    }
)


def settle_cleanup_exhausted_job(
    job_id: Any, *, attempt_id: Any = None
) -> HostedHarnessJob | None:
    """Settle a canceled job out of cleaning_up once cleanup retries are exhausted."""
    now = timezone.now()
    with transaction.atomic():
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(id=job_id)
            .first()
        )
        if job is None or job.cancel_requested_at is None:
            return None
        if job.state in _TERMINAL_STATES:
            return job
        attempt = None
        if attempt_id is not None:
            attempt = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update()
                .filter(id=attempt_id, job=job)
                .first()
            )
        if attempt is None:
            attempt = (
                HostedHarnessAttempt.no_workspace_objects.select_for_update()
                .filter(job=job)
                .order_by("-attempt_number")
                .first()
            )
        if attempt is not None:
            if attempt.state not in _TERMINAL_ATTEMPT_STATES:
                attempt.state = HostedHarnessAttempt.State.CANCELED
                if attempt.terminal_stage != "completed":
                    attempt.terminal_stage = "canceled"
                    attempt.terminal_reason = (
                        attempt.terminal_reason or job.cancel_reason or "user_canceled"
                    )
                attempt.save(
                    update_fields=[
                        "state",
                        "terminal_stage",
                        "terminal_reason",
                        "updated_at",
                    ]
                )
            _cancel_completion_missing_results(job, attempt)
            _settle_job(job, attempt, now)
        else:
            job.state = HostedHarnessJob.State.CANCELED
            job.current_stage = HostedHarnessJob.State.CANCELED
            job.terminal_at = now
            job.failure = None
            job.content_updated_at = now
            job.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "terminal_at",
                    "failure",
                    "content_updated_at",
                    "updated_at",
                    *finish_deferred_delete(job),
                ]
            )
            project_terminal_job_onto_run(job, now)
        return job


def _settle_job(
    job: HostedHarnessJob, attempt: HostedHarnessAttempt, now: datetime
) -> None:
    """End the locked job, keeping the last attempt's own outcome for diagnostics."""
    was_failed = job.state == HostedHarnessJob.State.FAILED
    metadata = job.payload.get("metadata") or {}
    # A Stop only overrides an unfinished attempt: one that had already completed
    # (its sandbox was only being torn down) stays completed, when every result is
    # in (see _cancel_completion_missing_results). A job queued again since that attempt
    # is stopped whatever the attempt's own ending.
    stopped = job.cancel_requested_at is not None and (
        attempt.terminal_stage != "completed" or attempt_displaced(attempt, job)
    )
    stage = "canceled" if stopped else attempt.terminal_stage
    snapshot_missing = (
        job.environment_id is None
        and job.test_execution_id is None
        and stage == "completed"
        # An adaptation, a design, a copy, or a benchmark worker is completed by its own flow, not by an authoring archive.
        and not metadata.get("adaptation")
        and not metadata.get("design")
        and not metadata.get("customization")
        and not metadata.get("benchmark_job")
        and not metadata.get("env_hub_job")
        and (
            (not job.run_test_id and not _scenario_only_source_build(job))
            or not metadata.get("authoring_object_key")
            or HostedHarnessScenario.no_workspace_objects.filter(job=job).count()
            != job.scenario_count
        )
    )
    if snapshot_missing:
        job.state = HostedHarnessJob.State.FAILED
    elif stage == "completed":
        job.state = HostedHarnessJob.State.COMPLETED
    elif stage == "canceled":
        job.state = HostedHarnessJob.State.CANCELED
    else:
        job.state = HostedHarnessJob.State.FAILED
    # Cleanup is an intermediate lifecycle stage. Once absence has been verified, expose the
    # guest's terminal stage so a completed job cannot remain visually stuck on cleaning_up.
    job.current_stage = (
        HostedHarnessJob.State.FAILED if snapshot_missing else stage or job.state
    )
    job.terminal_at = now
    job.failure = None if stopped else attempt.terminal_failure
    if snapshot_missing:
        job.failure = {
            "domain": "platform_sync",
            "stage": "validating_scenarios",
            "code": "authoring_snapshot_missing",
            "message": "Validated scenarios or their durable bundle are missing",
        }
    from simulate.services.harness_build_checkpoint import (
        clear_build_checkpoint_on_commit,
        should_delete_build_checkpoint_on_terminal,
    )

    deferred_fields = finish_deferred_delete(job)
    checkpoint_fields = (
        clear_build_checkpoint_on_commit(job)
        if should_delete_build_checkpoint_on_terminal(job)
        else []
    )
    job.content_updated_at = now
    job.save(
        update_fields=list(
            dict.fromkeys(
                [
                    "state",
                    "terminal_at",
                    "current_stage",
                    "failure",
                    "content_updated_at",
                    "updated_at",
                    *deferred_fields,
                    *checkpoint_fields,
                ]
            )
        )
    )
    schedule_job_sandbox_key_retirement(job.id)
    if (
        was_failed
        and job.state == HostedHarnessJob.State.COMPLETED
        and job.test_execution_id
    ):
        # A result that landed after the platform failed the job completes it now. The
        # Run failed with the job: put it back in transport, so the projection below
        # scores it from its calls instead of leaving it failed.
        TestExecution.no_workspace_objects.filter(
            id=job.test_execution_id, status=TestExecution.ExecutionStatus.FAILED
        ).update(
            status=TestExecution.ExecutionStatus.RUNNING,
            completed_at=None,
            error_reason=None,
        )
    if metadata.get("benchmark_job"):
        if job.state == HostedHarnessJob.State.COMPLETED:
            job.state = HostedHarnessJob.State.FAILED
            job.current_stage = HostedHarnessJob.State.FAILED
            job.failure = {
                "domain": "platform_sync",
                "stage": "running",
                "code": "benchmark_result_missing",
                "message": "E2B benchmark worker exited without a recorded result.",
            }
            job.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "failure",
                    "updated_at",
                ]
            )
        from simulate.services.public_benchmark_runtime.e2b_jobs import (
            reconcile_benchmark_job_failure,
        )

        reconcile_benchmark_job_failure(job)
        project_terminal_job_onto_run(job, now)
        return
    elif metadata.get("env_hub_job"):
        if job.state == HostedHarnessJob.State.COMPLETED or (
            job.state != HostedHarnessJob.State.CANCELED
            and not metadata.get("env_hub_job_result")
            and not job.failure
        ):
            job.state = HostedHarnessJob.State.FAILED
            job.current_stage = HostedHarnessJob.State.FAILED
            job.failure = {
                "domain": "platform_sync",
                "stage": "certifying",
                "code": "env_hub_result_missing",
                "message": "E2B env hub certifier exited without a recorded result.",
            }
            job.save(
                update_fields=[
                    "state",
                    "current_stage",
                    "failure",
                    "updated_at",
                ]
            )
        from simulate.services.env_hub.certification import (
            reconcile_env_hub_job_failure,
        )

        reconcile_env_hub_job_failure(job)
        project_terminal_job_onto_run(job, now)
        return
    if (
        job.environment_id is None
        and job.test_execution_id is None
        and job.state == HostedHarnessJob.State.COMPLETED
    ):
        from simulate.services.harness_build_questions import (
            activate_pending_agent_version,
        )
        from simulate.services.harness_versioning.nudges import schedule_reconcile
        from simulate.services.harness_versioning.rebuild import (
            schedule_deferred_activations,
        )

        if ((job.payload or {}).get("metadata") or {}).get("pending_agent_version_id"):
            completed_job_id = job.id

            def _activate_pending() -> None:
                refreshed = HostedHarnessJob.no_workspace_objects.filter(
                    id=completed_job_id
                ).first()
                if refreshed is not None:
                    activate_pending_agent_version(refreshed)

            transaction.on_commit(_activate_pending, robust=True)
        schedule_reconcile(job.id)
        schedule_deferred_activations(job.id)
    if (
        job.environment_id is None
        and job.test_execution_id is None
        and job.environment_version_id is None
        and job.state
        in (HostedHarnessJob.State.FAILED, HostedHarnessJob.State.CANCELED)
    ):
        from simulate.services.harness_versioning.nudges import schedule_reconcile

        schedule_reconcile(job.id)
    if (
        job.state == HostedHarnessJob.State.COMPLETED
        and not _scenario_only_source_build(job)
    ):
        built_job_id, built_attempt_id = str(job.id), str(attempt.id)
        transaction.on_commit(
            lambda: _ask_builder_to_check(built_job_id, built_attempt_id)
        )
    project_terminal_job_onto_run(job, now)


def _scenario_only_source_build(job: HostedHarnessJob) -> bool:
    from simulate.services.harness_reviewed_builds import sourced

    return sourced(job)


def _ask_builder_to_check(job_id: str, attempt_id: str) -> None:
    """Tell the builder session that built this environment to check it against the agent."""
    from simulate.models import HostedHarnessConversationMessage
    from simulate.services.hosted_harness_conversation import send_to_harness
    from simulate.services.hosted_harness_ingress import _public_base_url

    try:
        if not HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job_id=job_id, client_request_id=f"build-{attempt_id}"
        ).exists():
            return
        if HostedHarnessConversationMessage.no_workspace_objects.filter(
            conversation__job__id=job_id, client_request_id=f"check-{attempt_id}"
        ).exists():
            # send_to_harness still wakes the runtime on deduped messages; skip retries.
            return
        send_to_harness(
            HostedHarnessJob.no_workspace_objects.get(id=job_id),
            content="The environment is validated and sealed. Check it against the agent.",
            client_request_id=f"check-{attempt_id}",
            endpoint_base_url=_public_base_url(None),
            kind="post_build_check",
        )
    except Exception:
        logger.exception("builder_check_request_failed", job_id=job_id)


def fail_unscheduled(
    job: HostedHarnessJob, message: str, *, code: str = "scheduler_unavailable"
) -> datetime | None:
    """Fail a queued job whose workflow could not be started; returns when, or ``None``
    once the job had moved on."""
    now = timezone.now()
    marked = HostedHarnessJob.no_workspace_objects.filter(
        id=job.id, state=HostedHarnessJob.State.QUEUED
    ).update(
        state=HostedHarnessJob.State.FAILED,
        current_stage="failed",
        terminal_at=now,
        failure={
            "domain": "infrastructure",
            "stage": "queued",
            "code": code,
            "message": message,
        },
    )
    if marked:
        schedule_job_sandbox_key_retirement(job.id)
    if marked and job.fix_run_id is None and job.verify_of_id is None:
        schedule_environment_update(
            organization_id=job.organization_id,
            workspace_id=job.workspace_id,
            resource=EnvironmentUpdateResource.HARNESS_JOB,
            environment_id=job.environment_id or job.id,
            job_id=job.id,
            run_test_id=job.run_test_id,
            test_execution_id=job.test_execution_id,
            state=HostedHarnessJob.State.FAILED,
            stage="failed",
        )
    return now if marked else None


def project_terminal_job_onto_run(job: HostedHarnessJob, now: datetime) -> None:
    """Move a terminal job's Run, and the calls it left open, to their end states; a
    validation job's validation ends on commit."""
    from simulate.selectors.held_back import (
        coding_agent_failure_message,
        has_plain_words,
        person_failure_message,
    )
    from simulate.services.harness_versioning.validation import on_terminal

    on_terminal(job)
    if job.split == "train" and ((job.payload or {}).get("metadata") or {}).get(
        "policy_endpoint"
    ):
        from simulate.services.rl_evaluations import start_hosted_auto_evaluation

        try:
            start_hosted_auto_evaluation(job)
        except Exception:
            logger.exception("rl_hosted_auto_eval_start_failed", job_id=str(job.id))
    if not job.test_execution_id:
        return
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_failure,
    )

    failure = job.failure or {}
    message = failure.get("message")
    coding_agent_run = bool(
        ((job.payload or {}).get("metadata") or {}).get("coding_agent_key_id")
    )
    has_egress_code = failure.get("code") == EGRESS_BLOCKED
    if attribution_enabled() and job.state == HostedHarnessJob.State.FAILED:
        pub = public_failure(job)
        message = pub["message"] if pub else None
    elif (message or has_egress_code) and coding_agent_run:
        # A coding agent reads only fixed text: the stored message can end with guest output,
        # which can quote a held-back case. It stays on the job.
        message = coding_agent_failure_message(failure)
    elif (message or has_egress_code) and has_plain_words(failure):
        # A person's own run reads the plain words too, with what their agent printed after
        # them. A coding agent's key reads only the runs it started.
        message = person_failure_message(failure)
    calls = CallExecution.no_workspace_objects.filter(
        test_execution_id=job.test_execution_id
    )
    still_open = calls.filter(
        status__in=(
            CallExecution.CallStatus.PENDING,
            CallExecution.CallStatus.REGISTERED,
            CallExecution.CallStatus.ONGOING,
        )
    )
    # A call under way, or one still reading pending whose start had not arrived, may have workers' evidence to keep.
    ended = list(
        still_open.filter(
            status__in=(
                CallExecution.CallStatus.PENDING,
                CallExecution.CallStatus.ONGOING,
            )
        ).values_list("id", flat=True)
    )
    still_open.update(
        status=(
            CallExecution.CallStatus.CANCELLED
            if job.state == HostedHarnessJob.State.CANCELED
            else CallExecution.CallStatus.FAILED
        ),
        completed_at=now,
        **({"ended_reason": message} if message else {}),
    )
    # A call cut short keeps what its workers did before the end.
    for call_id in ended:
        transaction.on_commit(partial(dispatch_worker_read, call_id), robust=True)
    execution_status = {
        HostedHarnessJob.State.COMPLETED: TestExecution.ExecutionStatus.COMPLETED,
        HostedHarnessJob.State.CANCELED: TestExecution.ExecutionStatus.CANCELLED,
        HostedHarnessJob.State.FAILED: TestExecution.ExecutionStatus.FAILED,
    }[job.state]
    has_completed_calls = calls.filter(
        status=CallExecution.CallStatus.COMPLETED
    ).exists()
    # An in-run re-run stops only its chosen calls; the Run's other calls already
    # finished, so the Run settles from its calls whatever ended the re-run.
    rerun = bool((job.payload.get("metadata") or {}).get(RERUN_EXECUTION_KEYS))
    if execution_status == TestExecution.ExecutionStatus.COMPLETED or (
        rerun and has_completed_calls
    ):
        # Transport finished, scoring may not have: only a run still in
        # transport is moved, and only the settle decides it is done.
        in_transport = TestExecution.no_workspace_objects.filter(
            id=job.test_execution_id, status__in=TRANSPORT_RUN_STATUSES
        )
        if has_completed_calls:
            in_transport.update(
                status=TestExecution.ExecutionStatus.EVALUATING, error_reason=None
            )
            settle_run_after_commit(job.test_execution_id)
            if job.fix_run_id is None and job.verify_of_id is None:
                schedule_environment_update(
                    organization_id=job.organization_id,
                    workspace_id=job.workspace_id,
                    resource=EnvironmentUpdateResource.SIMULATION_RUN,
                    environment_id=job.environment_id or job.id,
                    run_test_id=job.run_test_id,
                    test_execution_id=job.test_execution_id,
                    state=TestExecution.ExecutionStatus.EVALUATING,
                )
        else:
            in_transport.update(
                status=execution_status, completed_at=now, error_reason=None
            )
            if job.fix_run_id is None and job.verify_of_id is None:
                schedule_environment_update(
                    organization_id=job.organization_id,
                    workspace_id=job.workspace_id,
                    resource=EnvironmentUpdateResource.SIMULATION_RUN,
                    environment_id=job.environment_id or job.id,
                    run_test_id=job.run_test_id,
                    test_execution_id=job.test_execution_id,
                    state=execution_status,
                )
            from simulate.services.harness_usage import finalize_run_cost

            transaction.on_commit(partial(finalize_run_cost, job.id), robust=True)
        from simulate.selectors.live_run import invalidate_live_run_snapshot

        invalidate_live_run_snapshot(job.test_execution_id)
        return
    TestExecution.no_workspace_objects.filter(id=job.test_execution_id).update(
        status=execution_status,
        completed_at=now,
        error_reason=message if job.state == HostedHarnessJob.State.FAILED else None,
    )
    from simulate.selectors.live_run import invalidate_live_run_snapshot

    invalidate_live_run_snapshot(job.test_execution_id)
    if job.fix_run_id is None and job.verify_of_id is None:
        schedule_environment_update(
            organization_id=job.organization_id,
            workspace_id=job.workspace_id,
            resource=EnvironmentUpdateResource.SIMULATION_RUN,
            environment_id=job.environment_id or job.id,
            run_test_id=job.run_test_id,
            test_execution_id=job.test_execution_id,
            state=execution_status,
        )
    from simulate.services.harness_usage import finalize_run_cost

    transaction.on_commit(partial(finalize_run_cost, job.id), robust=True)


def current_receipt_filter(job: HostedHarnessJob) -> Q:
    """Receipts that still represent results, not history retained for replacement."""
    scoped = Q(job_id=job.pk)
    metadata = job.payload.get("metadata") or {}
    rerun_keys = metadata.get(RERUN_EXECUTION_KEYS)
    if not rerun_keys:
        # Jobs created before attempt numbering was introduced kept the job at
        # zero while their first receipts were persisted as attempt one. Only
        # that legacy-zero state may read the adjacent attempt; current numbered
        # jobs must remain exact so stale replacement receipts stay excluded.
        if job.current_attempt_number == 0:
            return scoped & Q(attempt_number__in=(0, 1))
        return scoped & Q(attempt_number=job.current_attempt_number)

    # While the rerun is queued its attempt number has not advanced yet. Its
    # selection is already pending; unselected calls keep their earlier result.
    cycle_start = metadata.get("attempt_cycle_start")
    number = max(
        job.current_attempt_number, cycle_start if type(cycle_start) is int else 0
    )
    return scoped & ~Q(
        execution__execution_key__in=rerun_keys, attempt_number__lt=number
    )


def current_run_receipts(job: HostedHarnessJob) -> QuerySet[HostedHarnessReceipt]:
    return HostedHarnessReceipt.no_workspace_objects.filter(current_receipt_filter(job))


def update_execution_counts(job: HostedHarnessJob) -> None:
    # Receipt deliveries for parallel scenarios arrive independently. Lock the job projection
    # while taking the snapshot so a slower request cannot overwrite counters with an older view
    # after a faster request has already accounted a later receipt.
    with transaction.atomic():
        locked_job = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if not locked_job.test_execution_id:
            return
        receipts = current_run_receipts(locked_job)
        # Harness receipt outcomes answer "did the scenario satisfy its checks?"; TestExecution
        # counters answer "did the call transport complete?". Keep those dimensions separate so a
        # completed, playable call with a failed behavioural/evidence verdict is not reported as a
        # failed call.
        withheld_q = Q(
            **{
                f"execution__call_execution__call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True
            }
        ) | Q(
            execution__isnull=True,
            **{
                f"scenario__call_execution__call_metadata__{HARNESS_VERDICT_WITHHELD_KEY}": True
            },
        )
        scenario_completed = (
            receipts.filter(status="passed")
            .annotate(
                _withheld=Case(
                    When(withheld_q, then=Value(True)),
                    default=Value(False),
                    output_field=BooleanField(),
                )
            )
            .filter(_withheld=False)
            .count()
        )
        scenario_failed = receipts.filter(status__in=("failed", "errored")).count()
        # A run's calls hang off its executions, a build's off its scenarios. The calls
        # counted are those of the receipts counted above: a narrowed retry keeps the
        # results of the calls it did not run again.
        counted = receipts.values("id")
        calls = CallExecution.no_workspace_objects.filter(
            Q(hosted_registration__receipts__in=counted)
            | Q(hosted_harness_execution__receipt__in=counted),
            test_execution_id=locked_job.test_execution_id,
        ).distinct()
        calls_completed = calls.filter(
            status=CallExecution.CallStatus.COMPLETED
        ).count()
        calls_failed = calls.filter(
            status__in=(
                CallExecution.CallStatus.FAILED,
                CallExecution.CallStatus.CANCELLED,
            )
        ).count()
        TestExecution.no_workspace_objects.filter(
            id=locked_job.test_execution_id
        ).update(
            completed_calls=calls_completed,
            failed_calls=calls_failed,
        )
        # When every counted call in the run has reached a terminal state while the run
        # is still in a transport status (pending/queued/running), transition it cleanly
        # to EVALUATING and trigger settlement so a missed RUNNING update or terminal job
        # poll cannot leave the run stuck on Queued with an active Stop button.
        execution_state = (
            TestExecution.no_workspace_objects.filter(id=locked_job.test_execution_id)
            .values("status", "total_calls")
            .first()
        )
        terminal_calls = calls_completed + calls_failed
        if (
            execution_state is not None
            and execution_state["status"] in TRANSPORT_RUN_STATUSES
            and calls_completed > 0
            and (execution_state["total_calls"] or 0) > 0
            and terminal_calls >= int(execution_state["total_calls"])
            and not CallExecution.no_workspace_objects.filter(
                test_execution_id=locked_job.test_execution_id,
                status__in=(
                    CallExecution.CallStatus.PENDING,
                    CallExecution.CallStatus.REGISTERED,
                    CallExecution.CallStatus.ONGOING,
                ),
            ).exists()
        ):
            moved = TestExecution.no_workspace_objects.filter(
                id=locked_job.test_execution_id,
                status__in=TRANSPORT_RUN_STATUSES,
            ).update(
                status=TestExecution.ExecutionStatus.EVALUATING,
                error_reason=None,
            )
            if moved:
                settle_run_after_commit(locked_job.test_execution_id)
        # A queryset update bypasses ``auto_now``, so the content timestamp is set
        # explicitly here: scenarios finishing is exactly the kind of progress the
        # environments list means by "last updated".
        job_rows = HostedHarnessJob.no_workspace_objects.filter(id=locked_job.id)
        stale_jobs = job_rows.exclude(
            completed_count=scenario_completed, failed_count=scenario_failed
        )
        moved_job = stale_jobs.update(
            completed_count=scenario_completed,
            failed_count=scenario_failed,
            content_updated_at=timezone.now(),
        )
        if locked_job.fix_run_id is None and locked_job.verify_of_id is None:
            evaluating = (
                execution_state is not None
                and execution_state["status"] in TRANSPORT_RUN_STATUSES
                and calls_completed > 0
                and (execution_state["total_calls"] or 0) > 0
                and terminal_calls >= int(execution_state["total_calls"])
            )
            run_state: str | None
            if evaluating:
                run_state = TestExecution.ExecutionStatus.EVALUATING
            else:
                run_state = execution_state["status"] if execution_state else None
            schedule_environment_update(
                organization_id=locked_job.organization_id,
                workspace_id=locked_job.workspace_id,
                resource=EnvironmentUpdateResource.SIMULATION_RUN,
                environment_id=locked_job.environment_id or locked_job.id,
                run_test_id=locked_job.run_test_id,
                test_execution_id=locked_job.test_execution_id,
                state=run_state,
            )
            if moved_job:
                schedule_environment_update(
                    organization_id=locked_job.organization_id,
                    workspace_id=locked_job.workspace_id,
                    resource=EnvironmentUpdateResource.HARNESS_JOB,
                    environment_id=locked_job.environment_id or locked_job.id,
                    job_id=locked_job.id,
                    run_test_id=locked_job.run_test_id,
                    test_execution_id=locked_job.test_execution_id,
                    state=locked_job.state,
                    stage=locked_job.current_stage,
                )


def _keep_accepted_cancel(attempt: HostedHarnessAttempt) -> bool:
    """Record a cancel the job accepted as the ending of its current attempt, on the
    attempt read with its job under cleanup's locks: a poll that recorded a failure
    while the cancel was under way does not end the job failed. A completed ending
    stands, as does any ending, and its failure, of an attempt a later one replaced or
    whose job was queued again. True when the cancel is recorded here; the caller saves
    the attempt."""
    job = attempt.job
    if (
        job.cancel_requested_at is None
        or attempt.state == HostedHarnessAttempt.State.SUPERSEDED
        or attempt.attempt_number != job.current_attempt_number
        or attempt_displaced(attempt, job)
        or attempt.terminal_stage in ("completed", "canceled")
    ):
        return False
    attempt.terminal_stage = "canceled"
    attempt.terminal_reason = job.cancel_reason
    attempt.terminal_failure = None
    return True


def _attempt_terminal_state(attempt: HostedHarnessAttempt) -> str:
    if attempt.terminal_stage == "completed":
        return HostedHarnessAttempt.State.COMPLETED
    if attempt.terminal_stage == "canceled":
        return HostedHarnessAttempt.State.CANCELED
    return HostedHarnessAttempt.State.FAILED


def _provision_response(
    job: HostedHarnessJob, registrations: list[HostedHarnessScenario]
) -> dict[str, Any]:
    return {
        "result": {
            "run_test_id": str(job.run_test_id),
            "scenarios": [
                {
                    "scenario_key": item.scenario_key,
                    "scenario_id": str(item.scenario_id),
                }
                for item in registrations
            ],
        }
    }


def _call_for_registration(
    registration: HostedHarnessScenario,
    calls_by_key: dict[tuple[uuid.UUID, uuid.UUID | None], CallExecution],
) -> CallExecution | None:
    """Resolve a hosted scenario key to its exact dataset-row call.

    ``dataset_row`` is null only for registrations created by an older
    deployment. Their legacy datasets contain exactly one row, so a unique
    scenario match remains safe during a rolling upgrade.
    """
    if registration.dataset_row_id:
        return calls_by_key.get((registration.scenario_id, registration.dataset_row_id))
    matches = [
        call
        for (scenario_id, _row_id), call in calls_by_key.items()
        if scenario_id == registration.scenario_id
    ]
    return matches[0] if len(matches) == 1 else None


def _begin_response(
    job: HostedHarnessJob, registrations: list[HostedHarnessScenario]
) -> dict[str, Any]:
    return {
        "result": {
            "test_execution_id": str(job.test_execution_id),
            "scenarios": [
                {
                    "scenario_key": item.scenario_key,
                    "scenario_id": str(item.scenario_id),
                    "call_execution_id": str(item.call_execution_id),
                }
                for item in registrations
            ],
        }
    }

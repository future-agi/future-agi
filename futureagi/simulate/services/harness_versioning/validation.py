"""Validate an agent, environment and suite pairing with a run-less certify-only job.

The job certifies the pairing's bundle as a pinned run's miss does, but makes no
TestExecution and places no simulated call. It does start a build sandbox and, through the
harness's qualification, talks to the agent: model turns on the agent's own credentials, with
the simulator's side metered through the platform gateway. Only a check that ran fails a pairing: an exit 78 or a
certify that ended without a bundle. Any other ending leaves the pairing pending.
A newer move of the environment's default agent replaces any move still waiting.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Literal, NotRequired, TypedDict

import structlog
from django.contrib.auth import get_user_model
from django.db import transaction
from django.utils import timezone

from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    blocked_hosts_from,
    egress_blocked_message,
)
from simulate.models import (
    AgentVersion,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HarnessNudge,
    HarnessSuiteVersion,
    HostedHarnessJob,
)
from simulate.selectors.runs import validation_jobs
from simulate.services.harness_versioning import assembly
from simulate.services.hosted_harness import (
    CHECK_TIMED_OUT_CANCEL_REASON,
    RUN_DROPPED_METADATA,
    SUPERSEDED_MOVE_CANCEL_REASON,
    HostedHarnessError,
    ResolvedPins,
    create_hosted_job,
    fail_unscheduled,
    overlay_stage_outputs,
    pinned_stage_outputs,
)
from simulate.types import UnprovedNext

logger = structlog.get_logger(__name__)

# `save`: the reviewed changes a Validate composed, checked before Save makes them the defaults.
Purpose = Literal["agent_move", "recheck", "save", "prove"]
Proving = Literal["with_certify", "only"]
Caller = Literal["activation", "hand", "no_change", "land"]

# A check still running this long after it was asked for is stopped (`HARNESS_VALIDATION_CHECK_SECONDS`, two hours by
# default, so a suite of a thousand cases is proved). A slow worker or sandbox is ours, not the agent's: the check reads
# as unavailable and runs go ahead; the next check starts a fresh job.


def check_window() -> timedelta:
    from django.conf import settings

    return timedelta(
        seconds=int(getattr(settings, "HARNESS_VALIDATION_CHECK_SECONDS", 7200) or 7200)
    )


CHECK_TIMED_OUT = CHECK_TIMED_OUT_CANCEL_REASON
# The endings that are a check's verdict on the pairing; any other one is retried.
CHECK_FAILURES = frozenset({"authoring_runtime_validation_failed", EGRESS_BLOCKED})
# A check that never started for want of a usable callback URL; a restart fails alike.
_CALLBACK_URL_ERRORS = frozenset({"public_base_url_missing", "public_base_url_invalid"})
# A check that ended on our side, not the agent's: runs are not held for it.
CHECK_UNAVAILABLE: Final = "check_unavailable"
# What a run refused after a failed check is told, by the check's ending.
_FAILED_REASONS = {
    "authoring_runtime_validation_failed": "the agent did not pass this environment's checks",
    CHECK_TIMED_OUT: "the check did not finish within 45 minutes",
}
UNAVAILABLE_REASON = (
    "the check could not prepare this environment's test world on our side; runs go"
    " ahead without it"
)
# Whose failure it was, decided here because the agent can write the failure file it
# reads. The tables below are ALK's: agent-learning-kit ``fi/alk/harness/failure_record.py``
# (``_OWNED_PROCESSES``, ``_HARNESS_CODES``, ``_OWNED_SEED_DIAGNOSTICS``, ``_AGENT_OUTPUT``,
# ``_TYPED``). This is the platform's one copy; ``test_harness_failure_tables_contract``
# pins it to ALK's values, so a change on either side fails there.
# The processes ALK itself adds to a generated world (the managed world-db, the generated
# tool-proxy and mcp-toolbox). Any other process is the agent's or one of its services.
_OWNED_PROCESSES = frozenset({"world-db", "tool-proxy", "mcp-toolbox"})
# Codes ALK raises with an infrastructure domain at every raise site, whatever the process.
_INFRASTRUCTURE_CODES = frozenset(
    {
        "store_statement_failed",
        "resource_capacity_unknown",
        "resource_capacity_unavailable",
    }
)
# A canonical seed that failed only for ALK's own fingerprint check; any other seed
# failure is the agent's migration or seed content.
_CANONICAL_SEED = "canonical World IR could not be compiled or applied: "
_OWNED_SEED_DIAGNOSTICS = frozenset({"source_model_fingerprint_mismatch"})
# ALK's typed failure: ``stage/code (process): detail``.
_TYPED = re.compile(
    r"(?:ProcessRuntimeError: )?[a-z_]+/([a-z_]+)(?: \(([^)]+)\))?: (.*)"
)
# The line ALK prints for a failed validation, before the error and the agent's output.
_PHASE_LINE = re.compile(r"runtime validation: ([a-z_]+): (.*)")
# Only a runtime phase ends the check at once; ALK repairs or retries any other.
_ENDING_PHASE = "runtime"
# ALK ends a failure's own text with this and prints the agent's output lines after it
# (process_runtime ``_output_tail``).
_AGENT_OUTPUT = "; last output:"
# Causes that end every check of the same pairing on the same template the same way.
_REPEATING_CAUSES = frozenset({"seed_failed"})


def _ending(tail: str) -> tuple[str, str] | None:
    """ALK's phase line for the check's ending, as ``(phase, error)``: the first phase
    line, read only before any of the agent's output. ``None`` when that cannot be
    told: the log's start was cut off, the agent's output comes first, or the first
    phase line is one ALK repairs or retries (a later one may be the agent's)."""
    from simulate.services.hosted_harness_gateway import GUEST_LOG_CHARS

    if len(tail) >= GUEST_LOG_CHARS:
        return None
    for line in tail.splitlines():
        phase = _PHASE_LINE.fullmatch(line)
        if phase is not None:
            return (
                (phase.group(1), phase.group(2))
                if phase.group(1) == _ENDING_PHASE
                else None
            )
        if _AGENT_OUTPUT in line:
            return None
    return None


def platform_failure(failure: Any, failed_actions: Any = None) -> str | None:
    """Why a failed check ended on our side, or ``None`` when the agent failed it.

    Read only from ALK's phase line for the ending (see ``_ending``), never from the
    agent's output after it. Ours: ALK's typed failure on that line is an ``internal_*``
    code (an ALK bug), an infrastructure-only code, or a failure of a process ALK owns
    (a canonical seed only for ALK's own fingerprint check). A failed action probe, or
    anything else, is the agent's."""
    if failed_actions or not failure:
        return None
    # ALK's ``harness_failure`` record is never read here: the tested agent can write
    # the file it comes from, so it is shown as a diagnostic only.
    ending = _ending(str((failure.get("details") or {}).get("guest_log_tail") or ""))
    if ending is None:
        return None
    typed = _TYPED.fullmatch(ending[1])
    if typed is None:
        return None
    code, process, detail = typed.groups()
    if code.startswith("internal_") or code in _INFRASTRUCTURE_CODES:
        return code
    if process not in _OWNED_PROCESSES:
        return None
    if code != "seed_failed":
        return code
    if not detail.startswith(_CANONICAL_SEED):
        return None
    diagnostics = set(detail.removeprefix(_CANONICAL_SEED).split(", "))
    return code if diagnostics <= _OWNED_SEED_DIAGNOSTICS else None


def platform_failure_message(code: str | None) -> str:
    """Customer-safe message for a platform check failure, routed through C4 ``COPY``."""
    from simulate.services.harness_failure_attribution import (
        ATTRIBUTION_TITLES,
        COPY,
        PUBLIC_CODE_FOR_REASON,
        Attribution,
        render_code_sentence,
    )

    if isinstance(code, str) and code:
        if code in COPY and code != "internal_error":
            return render_code_sentence(code)
        mapped = PUBLIC_CODE_FOR_REASON.get(code)
        if mapped and mapped != "internal_error":
            return render_code_sentence(mapped)
    return (
        f"{ATTRIBUTION_TITLES[Attribution.PLATFORM_INTERNAL]}. Retrying usually works."
    )


def _template() -> str | None:
    """The sandbox template checks run on now, or ``None`` when none is pinned."""
    from simulate.services.hosted_sandbox.factory import sandbox_runtime_reference

    name, build = sandbox_runtime_reference()
    return f"{name}:{build}" if name else None


def repeats_unavailable(bundle: HarnessAssembledBundle) -> bool:
    """Whether this pending pairing's last check ended on our side for a cause that
    would end a new check the same way: same versions (the bundle) and the template the
    last check ran on."""
    last = (bundle.error or {}).get("last_attempt") or {}
    template = _template()
    return (
        bundle.state == HarnessAssembledBundle.State.PENDING
        and last.get("code") == CHECK_UNAVAILABLE
        and template is not None
        and last.get("template") == template
    )


FAILURE_SOURCE = "validation"
# A move whose validation ended before a check did is validated this many times more.
MOVE_RESTARTS = 1
# What a settled validation did with its move, kept apart from its outcome: a move not
# made yet is tried again by the next settle.
MOVE_RESULT = "validation_move_result"
MOVE_TRIES_KEY = "validation_move_tries"
MOVE_BUSY_WAITS_KEY = "validation_move_busy_waits"
MOVE_BUSY_WAIT_SINCE_KEY = "validation_move_busy_wait_since"
# Making a move that raises is recorded as failed at once, as an activation's failure is,
# and tried again this many times in all while no newer move replaces it.
MOVE_TRIES = 3
# Waiting for a busy environment to become idle is bounded by elapsed time (at least
# rebuild.NUDGE_STUCK_AFTER = 60 minutes), after which a hand-picked move ends as
# environment_not_ready rather than waiting forever.
MOVE_BUSY_WAITS = 30
MOVE_BUSY_WAIT_MAX = timedelta(minutes=60)
# A move still not made this long after its validation settled is made by the nudge tick.
MOVE_RETRY_AFTER = timedelta(minutes=2)


def is_live(job: HostedHarnessJob) -> bool:
    """Whether a validation job is still running."""
    return job.state in _LIVE_STATES


_LIVE_STATES = frozenset(
    set(HostedHarnessJob.State)
    - {
        HostedHarnessJob.State.COMPLETED,
        HostedHarnessJob.State.FAILED,
        HostedHarnessJob.State.CANCELED,
    }
)


class AgentMove(TypedDict):
    """A default-agent move that waits for its pairing to validate."""

    caller: Caller
    agent_version_id: str
    from_agent_version_id: str | None
    user_id: str | None
    nudge_id: str | None
    explicit: bool
    revalidated: bool
    restarts: int
    # A landing's default environment version before it landed, put back if the
    # move fails.
    from_environment_version_id: str | None
    # A follower's move to production: it waits on production staying this version.
    # Missing on moves stored before it was kept.
    production: NotRequired[bool]
    # A production move that changes only the environment's values.
    quiet: NotRequired[bool]
    # When this move was asked for and the hand-move timestamp already on the
    # environment then, so a later pin or hand choice supersedes a late completion.
    requested_at: NotRequired[str]
    from_hand_move_at: NotRequired[str | None]


class ValidationView(TypedDict):
    state: str
    job_id: str | None
    purpose: str | None
    finished_at: str | None
    error: dict[str, Any] | None


@dataclass(frozen=True)
class Validation:
    """A pairing's validation as started: already ``ready``, ``validating`` by ``job``, or
    ``check_unavailable`` when a new check would end on our side as the last one did."""

    state: Literal["ready", "validating", "check_unavailable"]
    bundle: HarnessAssembledBundle
    purpose: Purpose
    job: HostedHarnessJob | None = None

    @property
    def ready(self) -> bool:
        """Nothing to wait for: a move or run goes ahead now."""
        return self.state != "validating"

    def as_view(self) -> ValidationView:
        unavailable = self.state == CHECK_UNAVAILABLE
        last = (self.bundle.error or {}).get("last_attempt") or {}
        return {
            "state": self.state,
            "job_id": (
                str(self.job.id)
                if self.job is not None
                else last.get("job_id")
                if unavailable
                else None
            ),
            "purpose": self.purpose,
            "finished_at": None,
            "error": (
                {"code": CHECK_UNAVAILABLE, "reason": UNAVAILABLE_REASON}
                if unavailable
                else None
            ),
        }


def ended_on_our_side(job: HostedHarnessJob) -> bool:
    """Whether settling this failed check recorded it on its pairing as ending on our side."""
    bundle = (
        HarnessAssembledBundle._base_manager.filter(id=job.assembled_bundle_id).first()
        if job.assembled_bundle_id
        else None
    )
    last = (
        ((bundle.error or {}).get("last_attempt") or {}) if bundle is not None else {}
    )
    return last.get("code") == CHECK_UNAVAILABLE and last.get("job_id") == str(job.id)


def failed_reason(error: dict[str, Any]) -> str:
    """A failed check's reason in plain words, from its bundle's ``error``."""
    code = str(error.get("code"))
    reason = (
        egress_blocked_message(blocked_hosts_from(error)).removesuffix(".")
        if code == EGRESS_BLOCKED
        else _FAILED_REASONS.get(code, "the check failed")
    )
    actions = [
        str(one["action"])
        for one in error.get("failed_actions") or []
        if isinstance(one, dict) and one.get("action")
    ]
    if actions:
        reason += f" (failed actions: {', '.join(actions[:5])})"
    return reason


def certify_only(job: HostedHarnessJob) -> bool:
    """Whether ``job`` is a validation job, which certifies and runs nothing."""
    return ((job.payload or {}).get("metadata") or {}).get("certify_only") is True


def reads_agent(job: HostedHarnessJob) -> bool:
    """Whether a validation job first reads its agent version's tools."""
    return ((job.payload or {}).get("metadata") or {}).get("agent_reading") in (
        "before_certify",
        "before_proving",
        "only",
    )


def reading_only(job: HostedHarnessJob) -> bool:
    """Whether a validation job only reads its agent version's tools: the pairing is
    certified already."""
    return ((job.payload or {}).get("metadata") or {}).get("agent_reading") == "only"


def proving_only(job: HostedHarnessJob) -> bool:
    """Whether a validation job only proves the scenarios of a pairing already certified."""
    return ((job.payload or {}).get("metadata") or {}).get("scenario_proving") == "only"


def proves_scenarios(job: HostedHarnessJob) -> bool:
    """Whether a validation job proves every scenario, after certifying or on its own."""
    return ((job.payload or {}).get("metadata") or {}).get("scenario_proving") in (
        "with_certify",
        "only",
    )


def unread(agent_version: AgentVersion, runtime: Any) -> bool:
    """A version whose tools no build has read, started in our sandbox from source."""
    from simulate.services.agent_setup import stored_agent
    from simulate.services.harness_agent_versions import _payload_source

    return (
        runtime is not None
        and _payload_source(runtime)["kind"] in ("github", "archive")
        and stored_agent(agent_version.id) is None
    )


def needs_reading(
    environment: HostedHarnessJob,
    agent_version: AgentVersion,
    environment_version: HarnessEnvironmentVersion,
    runtime: Any,
) -> bool:
    """Whether a check of this pairing reads the agent version's tools: readiness
    compares them only for an agent other than the one the environment version was
    built with (whose tools are its contract's), and only an unread one."""
    return not assembly.same_bundle_agent(
        agent_version.id, environment_version.agent_version_id, environment
    ) and unread(agent_version, runtime)


def can_validate(environment: HostedHarnessJob, agent_version_id: Any) -> bool:
    """Whether a pairing of this agent version can be validated in ``environment``:
    certifying is on, the environment pins an agent and versions, and the version has a
    side row. A row a build recorded counts as none unless ``environment`` is the build
    made from it (``lent_side_row``)."""
    from simulate.services.harness_agent_versions import lent_side_row

    if not (
        assembly.certify_enabled()
        and environment.agent_version_id is not None
        and environment.environment_version_id is not None
        and environment.suite_version_id is not None
    ):
        return False
    runtime = (
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_version_id=agent_version_id
        )
        .defer("credential_blob")
        .first()
    )
    return lent_side_row(environment, runtime) is not None


def live_validation(bundle_id: Any) -> HostedHarnessJob | None:
    """The validation job still certifying this bundle, if any. A prove-only job re-proves a
    bundle already certified, so a run during it is safe and it is not counted here."""
    return (
        HostedHarnessJob.no_workspace_objects.filter(
            assembled_bundle_id=bundle_id,
            state__in=_LIVE_STATES,
            payload__metadata__certify_only=True,
        )
        .exclude(payload__metadata__contains={"scenario_proving": "only"})
        .order_by("-created_at")
        .first()
    )


def live_check(bundle_id: Any, *, reading: bool = True) -> HostedHarnessJob | None:
    """Any validation job still live on this bundle, prove-only jobs included; without ``reading``, a job that
    only reads the agent's tools is left out."""
    jobs = HostedHarnessJob.no_workspace_objects.filter(
        validation_jobs(),
        assembled_bundle_id=bundle_id,
        state__in=_LIVE_STATES,
    )
    if not reading:
        jobs = jobs.exclude(payload__metadata__contains={"agent_reading": "only"})
    return jobs.order_by("-created_at").first()


def validating(environment_id: Any, agent_version_id: Any) -> bool:
    """Whether a move of ``environment``'s default to this agent version is validating,
    or validated and still to be made."""
    moves = HostedHarnessJob.no_workspace_objects.filter(
        environment_id=environment_id,
        payload__metadata__validation_move__agent_version_id=str(agent_version_id),
    )
    return (
        moves.filter(validation_jobs(), state__in=_LIVE_STATES).exists()
        or _unmade(moves).exists()
    )


def agent_move(
    caller: Caller,
    locked: HostedHarnessJob,
    version: AgentVersion,
    *,
    user: Any = None,
    nudge: HarnessNudge | None = None,
    explicit: bool = False,
    from_environment_version_id: Any = None,
    production: bool = False,
    quiet: bool = False,
) -> AgentMove:
    """The move to make once the pairing of ``version`` with the defaults validates."""
    from simulate.services.harness_agent_versions import HAND_MOVE_KEY

    hand = ((locked.payload or {}).get("metadata") or {}).get(HAND_MOVE_KEY)
    return {
        "caller": caller,
        "agent_version_id": str(version.id),
        "from_agent_version_id": (
            str(locked.agent_version_id) if locked.agent_version_id else None
        ),
        "user_id": str(user.id) if getattr(user, "id", None) else None,
        "nudge_id": str(nudge.id) if nudge is not None else None,
        "explicit": explicit,
        "revalidated": False,
        "restarts": 0,
        "from_environment_version_id": (
            str(from_environment_version_id) if from_environment_version_id else None
        ),
        "production": production,
        "quiet": quiet,
        "requested_at": timezone.now().isoformat(),
        "from_hand_move_at": hand.get("at") if isinstance(hand, dict) else None,
    }


def gate_agent_move(
    caller: Caller,
    locked: HostedHarnessJob,
    version: AgentVersion,
    **move: Any,
) -> Validation | None:
    """Validate ``version`` with the environment's default pieces before it becomes the default agent. Returns the
    validation still running, which makes the move once the pairing passes; ``None`` when the move may be made now
    (already certified, or validation is not available here)."""
    validation = start_validation(
        locked,
        version,
        locked.environment_version,
        locked.suite_version,
        purpose="agent_move",
        move=agent_move(caller, locked, version, **move),
    )
    return validation if validation is not None and not validation.ready else None


def _proved_with(
    agent_version_id: Any,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
) -> bool:
    """Whether the pair holds any proof made with this agent version, its own or kept beside a newer one's. A pair
    with no recorded proofs, or an entry that names no agent version, says nothing against it."""
    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_versioning.versions import OTHER_AGENTS

    row = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version=suite_version, environment_version=environment_version
        )
        .values_list("proofs", "job__agent_version_id")
        .first()
    )
    if row is None or not isinstance(row[0], dict):
        return True
    proofs, row_agent = row
    agent = str(agent_version_id)
    for entry in proofs.values():
        if not isinstance(entry, dict):
            continue
        made = entry.get("agent_version_id") or row_agent
        if (
            made is None
            or str(made) == agent
            or agent in (entry.get(OTHER_AGENTS) or {})
        ):
            return True
    return False


def has_proofs(environment_version_id: Any, suite_version_id: Any) -> bool:
    """Whether this pair holds recorded proofs of its scenarios: the one reading of "proved" that Validate and Save
    both use."""
    from simulate.models import HarnessSuiteValidation

    return HarnessSuiteValidation.no_workspace_objects.filter(
        suite_version_id=suite_version_id,
        environment_version_id=environment_version_id,
    ).exists()


def _proves_pair(
    job: HostedHarnessJob,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
) -> bool:
    """Whether a running job records its proofs on this pair: a job proving other versions of the same bundle
    leaves this pair's cases unproved, so it is never joined."""
    return (
        job.suite_version_id == suite_version.id
        and job.environment_version_id == environment_version.id
    )


def start_validation(
    environment: HostedHarnessJob,
    agent_version: AgentVersion,
    environment_version: HarnessEnvironmentVersion | None,
    suite_version: HarnessSuiteVersion | None,
    *,
    purpose: Purpose,
    move: AgentMove | None = None,
    scenario_keys: list[str] | None = None,
) -> Validation | None:
    """Validate this pairing, unless its bundle is already certified or its last check
    ended on our side for a cause that repeats on the same template.

    ``scenario_keys`` limits a proving of a certified pairing to those cases; a pairing that
    still has to certify proves every case.

    Returns ``None`` when it cannot be validated (see ``can_validate``), as without an
    environment or suite version. A failed bundle
    is reset to pending; a validation already certifying the bundle is returned, carrying
    ``move`` from now on. A ``move`` replaces every other move still waiting on this
    environment. Takes the environment's lock; the job's workflow starts on commit.
    """
    from simulate.services.harness_versioning.backfill import effective_runtime
    from simulate.services.harness_versioning.versions import lock_environment

    if (
        environment_version is None
        or suite_version is None
        or not can_validate(environment, agent_version.id)
    ):
        return None
    with transaction.atomic():
        locked = lock_environment(environment)
        if move is not None:
            drop_waiting_moves(locked, move["agent_version_id"], by_hand=False)
        runtime = effective_runtime(
            locked,
            HarnessAgentVersionRuntime.no_workspace_objects.filter(
                agent_version_id=agent_version.id
            ).first(),
        )
        key = assembly.bundle_key(runtime, environment_version, suite_version)
        bundle, _ = HarnessAssembledBundle._base_manager.get_or_create(
            job_id=locked.id,
            assembly_key=key,
            defaults={
                "organization_id": locked.organization_id,
                "agent_version_id": agent_version.id,
                "environment_version_id": environment_version.id,
                "suite_version_id": suite_version.id,
                "state": HarnessAssembledBundle.State.PENDING,
            },
        )
        # Any check of an agent version whose tools no build has read reads them first: proving needs them.
        read = needs_reading(locked, agent_version, environment_version, runtime)
        certified = (
            bundle.state == HarnessAssembledBundle.State.READY and bundle.object_key
        )
        if certified and purpose == "recheck" and recertifies(bundle):
            # Made by an earlier harness than runs use now: certify it again.
            assembly.reset_outdated(bundle)
            certified = False
        if certified and (
            purpose == "prove"
            or (
                purpose == "agent_move"
                and not _proved_with(
                    agent_version.id, environment_version, suite_version
                )
            )
            or (
                purpose == "save"
                and not has_proofs(environment_version.id, suite_version.id)
            )
        ):
            # A person pressing Validate after a fix needs a new proof, never the certified shortcut; so does a move
            # to an agent version that never proved this pair's cases, which waits for the proof as it would for a
            # certify.
            live = live_check(bundle.id)
            if (
                live is not None
                and _proves_pair(live, environment_version, suite_version)
                and (move is None or _carry_move(live, move))
            ):
                return Validation("validating", bundle, purpose, live)
            job = _create_job(
                locked,
                runtime,
                agent_version,
                environment_version,
                suite_version,
                bundle,
                purpose=purpose,
                move=move,
                reading="before_proving" if read else None,
                proving="only",
                scenario_keys=scenario_keys,
            )
            job_id = job.id
            transaction.on_commit(lambda: _dispatch(job_id))
            logger.info("harness_pair_scenario_proving_started", **_check_log(job))
            return Validation("validating", bundle, purpose, job)
        # A certified pairing proves nothing more on a move: only an explicit Re-check reads its tools on their own.
        if (
            certified
            and read
            and purpose == "recheck"
            and live_validation(bundle.id) is None
        ):
            job = _create_job(
                locked,
                runtime,
                agent_version,
                environment_version,
                suite_version,
                bundle,
                purpose=purpose,
                move=move,
                reading="only",
            )
            job_id = job.id
            transaction.on_commit(lambda: _dispatch(job_id))
            logger.info("harness_pair_agent_reading_started", **_check_log(job))
            return Validation("validating", bundle, purpose, job)
        if certified:
            logger.info(
                "harness_pair_validation_reused",
                environment_id=str(locked.id),
                agent_version_id=str(agent_version.id),
                environment_version_id=str(environment_version.id),
                suite_version_id=str(suite_version.id),
                bundle_id=str(bundle.id),
                assembly_key=bundle.assembly_key,
                purpose=purpose,
                caller=move["caller"] if move else None,
            )
            return Validation("ready", bundle, purpose)
        if purpose != "recheck" and repeats_unavailable(bundle):
            logger.info(
                "harness_pair_check_unavailable_reused",
                environment_id=str(locked.id),
                agent_version_id=str(agent_version.id),
                bundle_id=str(bundle.id),
                cause=(bundle.error or {})["last_attempt"].get("cause"),
                purpose=purpose,
                caller=move["caller"] if move else None,
            )
            return Validation(CHECK_UNAVAILABLE, bundle, purpose)
        if bundle.state == HarnessAssembledBundle.State.FAILED:
            assembly.reset_failed(bundle)
        live = live_validation(bundle.id)
        if live is not None and (move is None or _carry_move(live, move)):
            return Validation("validating", bundle, purpose, live)
        job = _create_job(
            locked,
            runtime,
            agent_version,
            environment_version,
            suite_version,
            bundle,
            purpose=purpose,
            move=move,
            reading="before_certify" if read else None,
            proving="with_certify",
        )
        job_id = job.id
        transaction.on_commit(lambda: _dispatch(job_id))
    logger.info(
        "harness_pair_validation_started",
        **_check_log(job),
        caller=move["caller"] if move else None,
    )
    return Validation("validating", bundle, purpose, job)


def recertifies(bundle: HarnessAssembledBundle | None) -> bool:
    """Whether a Re-check certifies ``bundle`` again: its certificate was made by an
    earlier harness version than the organization's runs use now."""
    from simulate.services.harness_readiness.release import harness_outdated

    return (
        bundle is not None
        and bundle.state == HarnessAssembledBundle.State.READY
        and harness_outdated(bundle.certificate, bundle.organization_id) is not None
    )


def _carry_move(job: HostedHarnessJob, move: AgentMove) -> bool:
    """Give a running validation ``move``; ``False`` when it settled meanwhile."""
    locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job.id)
    metadata = (locked.payload or {}).get("metadata") or {}
    if locked.state not in _LIVE_STATES or metadata.get("validation_outcome"):
        return False
    _set_move(locked, move)
    return True


def _set_move(job: HostedHarnessJob, move: AgentMove | None) -> None:
    payload = dict(job.payload or {})
    payload["metadata"] = {**(payload.get("metadata") or {}), "validation_move": move}
    job.payload = payload
    job.save(update_fields=["payload", "updated_at"])


def drop_waiting_moves(
    locked: HostedHarnessJob, agent_version_id: Any, *, by_hand: bool = True
) -> None:
    """A move to ``agent_version_id`` was asked for on the locked environment: every
    move to another version still waiting on a validation never lands."""
    waiting = HostedHarnessJob.no_workspace_objects.select_for_update().filter(
        validation_jobs(),
        environment_id=locked.id,
        state__in=_LIVE_STATES,
        payload__metadata__validation_move__isnull=False,
    )
    held = by_hand and values_move_waiting(locked)
    for job in waiting:
        dropped = (job.payload.get("metadata") or {}).get("validation_move")
        if not dropped or dropped["agent_version_id"] == str(agent_version_id):
            continue
        _set_move(job, None)
        _record_dropped(locked, dropped, agent_version_id)
        purpose = (job.payload.get("metadata") or {}).get("validation_purpose")
        if purpose == "agent_move":
            # Nobody else waits on a move's check: stop its sandbox rather than run it out.
            from simulate.services.hosted_harness import request_cancellation

            request_cancellation(job, SUPERSEDED_MOVE_CANCEL_REASON)
        logger.info(
            "harness_pair_validation_move_dropped",
            environment_id=str(locked.id),
            job_id=str(job.id),
            agent_version_id=dropped["agent_version_id"],
            by_agent_version_id=str(agent_version_id),
        )
    # A settled validation's move still to be tried again is replaced by this one. Its
    # move is made under this lock, taken before the job's, so it waits for this one
    # and reads the replacement. A job row held by any other writer is passed over.
    unmade = (
        _unmade(HostedHarnessJob.no_workspace_objects.filter(environment_id=locked.id))
        .select_for_update(skip_locked=True)
        .order_by("updated_at")
    )
    for job in unmade:
        metadata = dict(job.payload.get("metadata") or {})
        replaced = metadata["validation_move"]
        metadata[MOVE_RESULT] = "replaced"
        job.payload = {**job.payload, "metadata": metadata}
        job.save(update_fields=["payload", "updated_at"])
        if replaced["agent_version_id"] != str(agent_version_id):
            _record_dropped(locked, replaced, agent_version_id)
        logger.info(
            "harness_pair_validation_move_replaced",
            environment_id=str(locked.id),
            job_id=str(job.id),
            agent_version_id=replaced["agent_version_id"],
            by_agent_version_id=str(agent_version_id),
        )
    if held and not values_move_waiting(locked):
        _check_held_landing(locked)


def _record_dropped(locked: HostedHarnessJob, move: Any, agent_version_id: Any) -> None:
    """Record that a move was dropped for one to ``agent_version_id``. Where that is the
    default kept, production's values are not made, so they are offered."""
    from simulate.services.harness_agent_versions import _record_activation
    from simulate.services.harness_versioning.nudges import (
        offer_quietly,
        schedule_reconcile,
    )

    kept = str(locked.agent_version_id) == str(agent_version_id)
    offered = kept and move.get("quiet")
    outcome = "not_requested" if offered else "superseded"
    _record_activation(move["agent_version_id"], {str(locked.id): outcome})
    if offered:
        offer_quietly(locked.id, move["agent_version_id"], outcome=outcome)
        schedule_reconcile(locked.id)


def values_move_waiting(locked: HostedHarnessJob) -> bool:
    """Whether a move to production that changes only the environment's values waits on
    a check, or is still to be made after one."""
    moves = HostedHarnessJob.no_workspace_objects.filter(
        validation_jobs(),
        environment_id=locked.id,
        payload__metadata__validation_move__quiet=True,
    )
    return moves.exclude(payload__metadata__has_key=MOVE_RESULT).exists()


def _create_job(
    locked: HostedHarnessJob,
    runtime: Any,
    agent_version: AgentVersion,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    bundle: HarnessAssembledBundle,
    *,
    purpose: Purpose,
    move: AgentMove | None,
    reading: Literal["before_certify", "before_proving", "only"] | None = None,
    proving: Proving | None = None,
    scenario_keys: list[str] | None = None,
) -> HostedHarnessJob:
    """The environment's job, pinned to the pairing; certifying is all it does, after
    reading the agent version's tools when ``reading`` says so."""
    from simulate.selectors.held_back import HELD_BACK_METADATA_KEY
    from simulate.services.harness_agent_versions import (
        apply_agent_version,
        own_credential_set,
    )

    payload = json.loads(json.dumps(locked.payload))
    if own_credential_set(runtime):
        apply_agent_version(payload, runtime, environment_id=locked.id)
    metadata = payload.setdefault("metadata", {})
    for name in (*RUN_DROPPED_METADATA, HELD_BACK_METADATA_KEY):
        metadata.pop(name, None)
    metadata.update(
        {
            "environment_job_id": str(locked.id),
            "certify_only": True,
            "validation_purpose": purpose,
            "check_template": _template(),
            "assembly": assembly.RunAssembly(
                bundle=bundle, key=bundle.assembly_key, cached=False, defaults=False
            ).as_metadata(),
        }
    )
    if move is not None:
        metadata["validation_move"] = move
    if reading is not None:
        metadata["agent_reading"] = reading
    if proving is not None:
        metadata["scenario_proving"] = proving
    if scenario_keys:
        metadata["scenario_keys"] = list(scenario_keys)
    payload.pop("job_id", None)
    payload.pop("run_id", None)
    # One key per check of this bundle, so two requests for the same check make one job,
    # and so one workflow; the bundle is the environment's for this pairing's hash.
    checks = HostedHarnessJob.no_workspace_objects.filter(
        validation_jobs(), assembled_bundle_id=bundle.id
    ).count()
    job, _ = create_hosted_job(
        locked.organization,
        payload,
        idempotency_key=f"validation:{bundle.id}:{checks + 1}",
        workspace=locked.workspace,
    )
    job.environment = locked
    job.run_test = locked.run_test
    job.agent_version = agent_version
    job.environment_version = environment_version
    job.suite_version = suite_version
    job.assembled_bundle = bundle
    job.bundle_digest = locked.bundle_digest
    from simulate.services.harness_releases import world_cache_value

    outputs = overlay_stage_outputs(
        list(locked.stage_outputs or []),
        pinned_stage_outputs(environment_version, suite_version),
    )
    # The copied release samples keep their REAL marker through the save.
    job.stage_outputs = world_cache_value(outputs)
    job.save(
        update_fields=[
            "environment",
            "run_test",
            "agent_version",
            "environment_version",
            "suite_version",
            "assembled_bundle",
            "bundle_digest",
            "stage_outputs",
            "updated_at",
        ]
    )
    job.stage_outputs = outputs
    return job


def _dispatch(job_id: Any) -> None:
    """Start the job's workflow; if it cannot start, the validation ends at once."""
    from simulate.services.hosted_harness_ingress import public_base_url
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    job = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    retry = job.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(job.id),
            public_base_url(),
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except HostedHarnessError as exc:
        failed = fail_unscheduled(job, exc.message, code=exc.code)
    except Exception:
        logger.exception("harness_pair_validation_dispatch_failed", job_id=str(job_id))
        failed = fail_unscheduled(
            job, "the pairing's validation could not be scheduled"
        )
    else:
        return
    if failed:
        finish_validation(job_id)


def on_terminal(job: HostedHarnessJob) -> None:
    """End a validation job's validation once its terminal state commits."""
    if certify_only(job):
        job_id = job.id
        transaction.on_commit(lambda: finish_validation(job_id))


def check_deadline(job: HostedHarnessJob) -> Any:
    """When a validation job is stopped: ``check_window()`` after its latest sandbox
    launched, so time queued for a runner never counts; from its creation before one."""
    launched = (
        job.attempts.order_by("-attempt_number")
        .values_list("created_at", flat=True)
        .first()
    )
    return (launched or job.created_at) + check_window()


def overdue(job: HostedHarnessJob) -> bool:
    """Whether a live validation job has run past its deadline and is to be stopped."""
    return (
        certify_only(job)
        and job.state in _LIVE_STATES
        and job.state != HostedHarnessJob.State.WAITING_FOR_CAPACITY
        and check_deadline(job) <= timezone.now()
        and (job.cancel_requested_at is None or job.cancel_reason == CHECK_TIMED_OUT)
    )


def _check_log(job: HostedHarnessJob) -> dict[str, Any]:
    """The fields every log line of a check carries: its pairing, hash and duration."""
    bundle = job.assembled_bundle
    end = job.terminal_at or timezone.now()
    return {
        "job_id": str(job.id),
        "environment_id": str(job.environment_id),
        "agent_version_id": str(job.agent_version_id),
        "environment_version_id": str(job.environment_version_id),
        "suite_version_id": str(job.suite_version_id),
        "bundle_id": str(job.assembled_bundle_id),
        "assembly_key": bundle.assembly_key if bundle is not None else None,
        "purpose": ((job.payload or {}).get("metadata") or {}).get(
            "validation_purpose"
        ),
        "duration_seconds": round((end - job.created_at).total_seconds(), 1),
    }


def finish_validation(job_id: Any) -> str | None:
    """Settle the pairing a terminal validation job checked, then act on the outcome.

    Returns ``ready``, ``failed`` (the agent failed a check: the pairing is failed),
    ``unavailable`` (the check failed on our side: the pairing stays pending and holds
    nothing back) or ``retry`` (it ended before a check did: the pairing stays pending),
    or ``None`` when the job is not terminal, or was settled before with its move, if it
    carries one, made. A settled job whose move was not made yet makes it now.
    """
    seen = HostedHarnessJob.no_workspace_objects.get(id=job_id)
    known = (seen.payload or {}).get("metadata") or {}
    if seen.state not in _LIVE_STATES and known.get("validation_outcome") is not None:
        # Settled before, so only its move can be left. The job's row is not locked
        # here: making the move locks the environment first, as a keep does.
        if not _move_pending(known):
            return None
        _finish_move(job_id)
        outcome = known["validation_outcome"]
        return str(outcome) if outcome is not None else None
    with transaction.atomic():
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job_id)
        metadata = dict((job.payload or {}).get("metadata") or {})
        if job.state in _LIVE_STATES:
            return None
        outcome = metadata.get("validation_outcome")
        settled = outcome is None
        if settled:
            outcome = _settle_bundle(job)
            payload = dict(job.payload or {})
            payload["metadata"] = {**metadata, "validation_outcome": outcome}
            job.payload = payload
            job.save(update_fields=["payload", "updated_at"])
        elif not _move_pending(metadata):
            return None
    if settled:
        logger.info(
            "harness_pair_validation_finished",
            **_check_log(job),
            outcome=outcome,
            code=(
                CHECK_TIMED_OUT
                if job.cancel_reason == CHECK_TIMED_OUT
                else (job.failure or {}).get("code")
            ),
        )
    _finish_move(job_id)
    return str(outcome) if outcome is not None else None


def _move_pending(metadata: dict[str, Any]) -> bool:
    return bool(metadata.get("validation_move")) and MOVE_RESULT not in metadata


def _finish_move(job_id: Any) -> None:
    """Make a settled validation's move, once: the move and the record that it was made
    commit together, so a worker stopped in between leaves it for the next settle. The
    environment is locked before the job, as a newer choice locks them, so a choice
    that replaced this move meanwhile is read here rather than passed over."""
    from simulate.services.harness_versioning.versions import lock_environment

    with transaction.atomic():
        seen = HostedHarnessJob.no_workspace_objects.get(id=job_id)
        if not _move_pending((seen.payload or {}).get("metadata") or {}):
            return
        environment = (
            HostedHarnessJob.no_workspace_objects.filter(id=seen.environment_id).first()
            if seen.environment_id is not None
            else None
        )
        if environment is not None:
            lock_environment(environment)
        job = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job_id)
        metadata = dict((job.payload or {}).get("metadata") or {})
        if not _move_pending(metadata):
            return
        tries = int(metadata.get(MOVE_TRIES_KEY) or 0) + 1
        busy_waits = int(metadata.get(MOVE_BUSY_WAITS_KEY) or 0)
        busy_wait_since: datetime | None = None
        raw_busy_since = metadata.get(MOVE_BUSY_WAIT_SINCE_KEY)
        if isinstance(raw_busy_since, str) and raw_busy_since:
            try:
                busy_wait_since = datetime.fromisoformat(raw_busy_since)
            except ValueError:
                busy_wait_since = None
        result, again = _after_move_validated(
            job,
            metadata["validation_move"],
            metadata["validation_outcome"],
            tries=tries,
            busy_waits=busy_waits,
            busy_wait_since=busy_wait_since,
        )
        # Waiting for the environment advances its own time-bounded wait state, not MOVE_TRIES.
        if again and result == "environment_busy":
            metadata.setdefault(MOVE_BUSY_WAIT_SINCE_KEY, timezone.now().isoformat())
            metadata[MOVE_BUSY_WAITS_KEY] = busy_waits + 1
        else:
            metadata[MOVE_TRIES_KEY] = tries
        if not again:
            metadata[MOVE_RESULT] = result
        job.payload = {**(job.payload or {}), "metadata": metadata}
        job.save(update_fields=["payload", "updated_at"])
        quiet = metadata["validation_move"].get("quiet")
        if quiet and not again and result not in ("activated", "validating"):
            _check_held_landing(job.environment)


def _unmade(jobs: Any) -> Any:
    """The settled validations among ``jobs`` whose move was not made."""
    return (
        jobs.filter(
            validation_jobs(),
            payload__metadata__validation_outcome__isnull=False,
            payload__metadata__validation_move__isnull=False,
        )
        .exclude(state__in=_LIVE_STATES)
        .exclude(payload__metadata__validation_move=None)
        .exclude(**{f"payload__metadata__{MOVE_RESULT}__isnull": False})
    )


def unfinished_moves(*, limit: int) -> list[Any]:
    """Environments with a settled validation whose move was not made, up to ``limit``,
    longest waiting first. A validation settled within ``MOVE_RETRY_AFTER`` is left to
    the settle still running."""
    jobs = (
        _unmade(
            HostedHarnessJob.no_workspace_objects.filter(
                updated_at__lte=timezone.now() - MOVE_RETRY_AFTER
            )
        )
        .order_by("updated_at")
        .values_list("environment_id", flat=True)
    )
    return list(dict.fromkeys(jobs[:limit]))


def finish_unfinished_moves(environment_id: Any) -> None:
    """Make every move the environment's settled validations left unmade."""
    jobs = (
        _unmade(
            HostedHarnessJob.no_workspace_objects.filter(environment_id=environment_id)
        )
        .order_by("updated_at")
        .values_list("id", flat=True)
    )
    for job_id in jobs:
        finish_validation(job_id)


def _settle_bundle(job: HostedHarnessJob) -> str:
    if job.assembled_bundle_id is None:
        return "retry"
    bundle = (
        HarnessAssembledBundle._base_manager.select_for_update()
        .filter(id=job.assembled_bundle_id)
        .first()
    )
    if bundle is None:
        return "retry"
    if bundle.state == HarnessAssembledBundle.State.READY and bundle.object_key:
        return "ready"
    failure = job.failure or {}
    code = failure.get("code") or job.state
    if job.cancel_reason == CHECK_TIMED_OUT:
        code = CHECK_TIMED_OUT
        failure = {"message": _FAILED_REASONS[CHECK_TIMED_OUT]}
    cause = (
        code
        if code in ("certify_incomplete", CHECK_TIMED_OUT)
        else (
            platform_failure(failure, (bundle.error or {}).get("failed_actions"))
            if code == "authoring_runtime_validation_failed"
            else None
        )
    )
    if cause is not None:
        if bundle.state == HarnessAssembledBundle.State.PENDING:
            last: dict[str, Any] = {
                "code": CHECK_UNAVAILABLE,
                "cause": cause,
                "at": timezone.now().isoformat(),
                "job_id": str(job.id),
            }
            if cause in _REPEATING_CAUSES or cause.startswith("internal_"):
                last["template"] = (job.payload.get("metadata") or {}).get(
                    "check_template"
                )
            bundle.error = {"last_attempt": last}
            bundle.save(update_fields=["error", "updated_at"])
        logger.warning("harness_pair_check_unavailable", **_check_log(job), cause=cause)
        return "unavailable"
    if code in CHECK_FAILURES:
        if bundle.state == HarnessAssembledBundle.State.PENDING:
            from simulate.services.harness_failure_attribution import (
                public_failure_for_dict,
            )

            pub = public_failure_for_dict(failure, can_retry=False)
            bundle.state = HarnessAssembledBundle.State.FAILED
            bundle.error = {
                "code": code,
                "message": str(failure.get("message") or "")[:1000],
                "run_id": str(job.id),
                "source": FAILURE_SOURCE,
            }
            if code == EGRESS_BLOCKED:
                hosts = blocked_hosts_from(failure)
                if hosts:
                    bundle.error["blocked_hosts"] = hosts
            if pub:
                bundle.error["public_code"] = pub["code"]
                bundle.error["public_message"] = pub["message"]
            excerpt = assembly.reported_excerpt(failure, audience="staff")
            if excerpt:
                bundle.error["excerpt"] = excerpt
            bundle.save(update_fields=["state", "error", "updated_at"])
        return "failed"
    if bundle.state == HarnessAssembledBundle.State.PENDING:
        bundle.error = {
            "last_attempt": {
                "code": code,
                "at": timezone.now().isoformat(),
                "job_id": str(job.id),
            }
        }
        bundle.save(update_fields=["error", "updated_at"])
    return "retry"


def _hand_pick(move: AgentMove) -> bool:
    return move["caller"] == "hand" or move["explicit"]


def _after_move_validated(
    job: HostedHarnessJob,
    move: AgentMove,
    outcome: str,
    *,
    tries: int = 1,
    busy_waits: int = 0,
    busy_wait_since: datetime | None = None,
) -> tuple[str, bool]:
    """Act on a settled validation's move: its result, and whether it is to be tried
    again (a hand pick is waiting, or making the move raised with tries left). A
    failure is recorded as the move's activation at once; a later try records only
    a move that lands, so it never overwrites what a newer move recorded."""
    from simulate.services.harness_agent_versions import _record_activation

    by_hand = _hand_pick(move)
    again = False

    environment = (
        HostedHarnessJob.no_workspace_objects.filter(id=job.environment_id).first()
        if job.environment_id is not None
        else None
    )
    if environment is None:
        result = "environment_gone"
    elif outcome in ("ready", "unavailable"):
        # A check that ended on our side holds no move back, as before checks.
        try:
            result = complete_move(
                environment,
                move,
                pair=(job.environment_version_id, job.suite_version_id),
                retrying=busy_waits > 0,
            )
        except Exception:  # noqa: BLE001 - recorded, as an activation's failure is
            logger.exception(
                "harness_pair_validation_move_failed",
                environment_id=str(job.environment_id),
                agent_version_id=move["agent_version_id"],
                tries=tries,
            )
            result = "failed"
            again = tries < MOVE_TRIES
    elif (
        outcome == "retry"
        and (job.failure or {}).get("code") not in _CALLBACK_URL_ERRORS
        and move.get("restarts", 0) < MOVE_RESTARTS
    ):
        result = _restart(environment, job, move)
    else:
        result = "pair_failed" if outcome == "failed" else "validation_retry"
        if not by_hand:
            # Production may be offered below, under the environment's lock: taken
            # before any version's row, in the order a hand pick takes them.
            HostedHarnessJob.no_workspace_objects.select_for_update().filter(
                id=environment.id
            ).first()
        if move["caller"] == "land":
            _put_back_landing(environment, job, move)
    if by_hand and result == "environment_busy":
        # Only the validation keeps the picker, original default and checked pair.
        # Recording a busy activation would also queue a background move without them.
        elapsed = (
            timezone.now() - busy_wait_since
            if busy_wait_since is not None
            else timedelta(0)
        )
        if elapsed < MOVE_BUSY_WAIT_MAX:
            again = True
        else:
            result = "environment_not_ready"
            _record_activation(
                move["agent_version_id"], {str(job.environment_id): result}
            )
    elif result != "activated" and (tries == 1 or result == "failed"):
        # A move's own replayed steps record its activation.
        _record_activation(move["agent_version_id"], {str(job.environment_id): result})
    if environment and not by_hand and result in ("pair_failed", "validation_retry"):
        _offer_production(environment, job.agent_version)
    logger.info(
        "harness_pair_validation_move",
        **{**_check_log(job), "agent_version_id": move["agent_version_id"]},
        from_agent_version_id=move["from_agent_version_id"],
        caller=move["caller"],
        check=outcome,
        outcome=result,
        tries=tries,
    )
    return result, again


def _offer_production(environment: HostedHarnessJob, version: Any) -> None:
    """A check ended without its move, and nobody picked that version: production's,
    whose own move it was or was dropped for it, is offered."""
    from simulate.services.harness_agent_versions import (
        _record_activation,
        _side_row,
        production_of,
    )
    from simulate.services.harness_versioning import read as reads
    from simulate.services.harness_versioning.nudges import (
        offer_quietly,
        schedule_reconcile,
    )

    production = production_of(version.agent_definition_id)
    if production is None:
        return
    report = getattr(_side_row(production.id), "preflight_report", None)
    outcome = reads._activation_outcome(report, environment.id)
    if outcome == "superseded" and production.id != version.id:
        _record_activation(production.id, {str(environment.id): "not_requested"})
        outcome = "not_requested"
    offer_quietly(environment.id, production.id, outcome=outcome)
    schedule_reconcile(environment.id)


def _check_held_landing(environment: HostedHarnessJob | None) -> None:
    """A values move was not made: the default's rebuild that landed under it, whose
    check would have dropped it, is checked now."""
    from simulate.services.harness_versioning.versions import lock_environment

    if environment is None or environment.deleted:
        return
    locked = lock_environment(environment)
    default, landed = locked.agent_version, locked.environment_version
    nudge = landed.nudge if landed is not None else None
    if default and landed and nudge and nudge.trigger_agent_version_id == default.id:
        gate_agent_move(
            "land",
            locked,
            default,
            user=nudge.answered_by,
            nudge=nudge,
            from_environment_version_id=landed.parent_id,
        )


def _restart(
    environment: HostedHarnessJob, job: HostedHarnessJob, move: AgentMove
) -> str:
    """Validate a move's pairing once more after an ending that was not a check."""
    version = AgentVersion.no_workspace_objects.filter(
        id=move["agent_version_id"]
    ).first()
    if version is None:
        return "discarded"
    again: AgentMove = {**move, "restarts": move.get("restarts", 0) + 1}
    started = start_validation(
        environment,
        version,
        job.environment_version,
        job.suite_version,
        purpose="agent_move",
        move=again,
    )
    if started is None:
        return "validation_retry"
    if started.ready:
        return complete_move(
            environment, again, pair=(job.environment_version_id, job.suite_version_id)
        )
    return "validating"


def _put_back_landing(
    environment: HostedHarnessJob, job: HostedHarnessJob, move: AgentMove
) -> None:
    """A landing whose agent will not move: its environment version was built for that
    agent, so the default environment version goes back to the one before it."""
    from simulate.services.harness_versioning.versions import move_default

    before = move.get("from_environment_version_id")
    if not before:
        return
    try:
        move_default(
            environment,
            "environment",
            before,
            expected_default_id=job.environment_version_id,
        )
    except HostedHarnessError as exc:
        logger.info(
            "harness_pair_validation_landing_kept",
            environment_id=str(environment.id),
            environment_version_id=str(job.environment_version_id),
            reason=exc.code,
        )
        return
    logger.info(
        "harness_pair_validation_landing_put_back",
        environment_id=str(environment.id),
        environment_version_id=before,
    )


def complete_move(
    environment: HostedHarnessJob,
    move: AgentMove,
    *,
    pair: tuple[Any, Any],
    retrying: bool = False,
) -> str:
    """Make the validated agent version the default, then replay its caller's steps.

    ``pair`` is the environment and suite versions validated with it. Re-checks what an
    activation checks. A default agent that moved meanwhile was a newer choice, which
    stands: ``superseded``. When only the environment or suite default moved, one
    validation of the same agent version against the new defaults starts. Returns the
    outcome.
    """
    from simulate.services.harness_agent_versions import (
        HAND_MOVE_KEY,
        POLICY_FOLLOW,
        _busy,
        _moved_by_hand_since,
        _side_row,
        _turned_down,
        environment_policy,
        hand_move,
        lock_agent_production,
        takes_values_back,
    )
    from simulate.services.harness_versioning.nudges import (
        offer_quietly,
        replace_offer,
        schedule_environment_nudge,
        schedule_reconcile,
    )
    from simulate.services.harness_versioning.versions import (
        UNREADY_STATES,
        lock_environment,
        move_agent,
    )
    from simulate.services.hosted_harness import agent_version_pickable

    with transaction.atomic():
        locked = lock_environment(environment)
        version = AgentVersion.no_workspace_objects.filter(
            id=move["agent_version_id"]
        ).first()
        if version is None:
            return "discarded"
        if locked.agent_version_id == version.id:
            return "already_default"
        if not agent_version_pickable(locked, version.id):
            return "discarded"
        if _busy(locked):
            if _hand_pick(move) and locked.state in UNREADY_STATES:
                return "environment_not_ready"
            return "environment_busy"
        picker_user_id = move.get("user_id")
        if _hand_pick(move) and picker_user_id and locked.workspace_id is not None:
            picker = _user(picker_user_id)
            if picker is None or not picker.can_write_to_workspace(locked.workspace):
                return "superseded"
        current = str(locked.agent_version_id) if locked.agent_version_id else None
        landing = move["caller"] in ("land", "no_change")
        if current != move["from_agent_version_id"] or (
            landing and takes_values_back(locked, version)
        ):
            return "superseded"
        if move.get("production"):
            # As at the activation: still following, and the version still
            # production.
            if environment_policy(locked) != POLICY_FOLLOW:
                replace_offer(locked.id, version)
                if not move.get("quiet"):
                    schedule_environment_nudge(
                        locked.id, version.id, default_moved=False
                    )
                return "pinned"
            lock_agent_production(version.agent_definition_id)
            if not AgentVersion._base_manager.filter(
                id=version.id,
                status=AgentVersion.StatusChoices.ACTIVE,
                deleted=False,
            ).exists():
                return "superseded"
        if move["caller"] == "activation" and not move["explicit"]:
            runtime = _side_row(version.id)
            reason = (
                _turned_down(locked, version, runtime) if runtime is not None else None
            )
            if reason is not None:
                return reason
        hand_meta = ((locked.payload or {}).get("metadata") or {}).get(HAND_MOVE_KEY)
        current_hand_at = hand_meta.get("at") if isinstance(hand_meta, dict) else None
        if (
            "from_hand_move_at" in move and current_hand_at != move["from_hand_move_at"]
        ) or _moved_by_hand_since(locked, move.get("requested_at")):
            return "superseded"
        if (locked.environment_version_id, locked.suite_version_id) != tuple(pair):
            result = _revalidate(locked, version, move)
            if result == "superseded" and move.get("quiet"):
                # Nobody chose this: production's version is offered. The word given
                # is the one returned here, which _after_move_validated records as
                # the environment's activation on the move's first try.
                offer_quietly(locked.id, version.id, outcome="not_requested")
                schedule_reconcile(locked.id)
                return "not_requested"
            return result
        outgoing = locked.agent_version_id
        hand = move["caller"] == "no_change" or _hand_pick(move)
        try:
            with transaction.atomic():
                move_agent(
                    locked,
                    version,
                    moved=(
                        hand_move(_user(move["user_id"]), version.id) if hand else None
                    ),
                )
        except HostedHarnessError as exc:
            return exc.code
        _replay_after_move(locked, version, move, outgoing=outgoing)
    return "activated"


def _revalidate(
    locked: HostedHarnessJob, version: AgentVersion, move: AgentMove
) -> str:
    """The environment or suite default moved while validating: validate once more
    against the new ones."""
    if move["revalidated"]:
        return "superseded"
    again: AgentMove = {**move, "revalidated": True}
    validation = start_validation(
        locked,
        version,
        locked.environment_version,
        locked.suite_version,
        purpose="agent_move",
        move=again,
    )
    if validation is None:
        return "superseded"
    if not validation.ready:
        return "validating"
    return complete_move(
        locked, again, pair=(locked.environment_version_id, locked.suite_version_id)
    )


def _replay_after_move(
    locked: HostedHarnessJob,
    version: AgentVersion,
    move: AgentMove,
    *,
    outgoing: Any,
) -> None:
    """The steps each caller takes after a move of its own."""
    from simulate.services.harness_agent_versions import _record_activation
    from simulate.services.harness_versioning.nudges import nudge_after_move

    caller = move["caller"]
    if caller in ("activation", "hand"):
        nudge_after_move(
            locked, version, outgoing=outgoing, quiet=bool(move.get("quiet"))
        )
    if caller == "land":
        from simulate.services.harness_versioning.rebuild import _record_agent_move

        nudge = (
            HarnessNudge.no_workspace_objects.filter(id=move["nudge_id"]).first()
            if move["nudge_id"]
            else None
        )
        if nudge is not None:
            _record_agent_move(locked, nudge)
            return
    if caller == "no_change" and locked.environment_version_id:
        HarnessEnvironmentVersion.no_workspace_objects.filter(
            id=locked.environment_version_id
        ).update(agent_version_id=version.id, updated_at=timezone.now())
    _record_activation(version.id, {str(locked.id): "activated"})


def _user(user_id: str | None) -> Any:
    if not user_id:
        return None
    return get_user_model().objects.filter(id=user_id).first()


def failed_check(bundle: HarnessAssembledBundle | None) -> bool:
    """Whether a validation failed the pairing: runs of it are refused until it is
    checked again."""
    return (
        bundle is not None
        and bundle.state == HarnessAssembledBundle.State.FAILED
        and (bundle.error or {}).get("source") == FAILURE_SOURCE
    )


def require_pair_runnable(
    environment: HostedHarnessJob, resolved: ResolvedPins
) -> None:
    """Refuse a run of a pairing that is validating or whose validation failed.

    A pairing failed by an ordinary run is not refused: the next run certifies again.
    """
    if resolved.runtime is None:
        return
    key = resolved.assembly_key or assembly.bundle_key(
        resolved.runtime, resolved.environment_version, resolved.suite_version
    )
    bundle = HarnessAssembledBundle._base_manager.filter(
        job_id=environment.id, assembly_key=key
    ).first()
    if bundle is None:
        return
    live = live_validation(bundle.id)
    if live is not None:
        deadline = check_deadline(live)
        retry_after = max(60, int((deadline - timezone.now()).total_seconds()))
        raise HostedHarnessError(
            "pair_validating",
            "These versions are being checked together. Run them again when the "
            f"check ends, at the latest in {-(-retry_after // 60)} minutes.",
            status_code=409,
            retryable=True,
            details={
                "retry_after": retry_after,
                "check": {"job_id": str(live.id), "deadline_at": deadline.isoformat()},
            },
        )
    if failed_check(bundle):
        error = bundle.error or {}
        reason = failed_reason(error)
        raise HostedHarnessError(
            "pair_failed",
            f"These versions failed their check together: {reason}. Fix them, or check "
            "again from Ready to run.",
            status_code=409,
            details={"reason_code": error.get("code"), "reason": reason},
        )


# What a run does with cases held back only because they are not validated on its pairing.


def unproved_next(
    environment: HostedHarnessJob,
    agent_version: AgentVersion | None,
    bundle: HarnessAssembledBundle | None,
) -> UnprovedNext | None:
    """Read from the pairing's bundle, writing nothing: validate first (the run starts the check and is asked again),
    or run them unvalidated (the last check ended on our side for a cause that repeats here). ``None`` when no check
    can run here or one already runs."""
    if agent_version is None or not can_validate(environment, agent_version.id):
        return None
    if bundle is not None and live_check(bundle.id) is not None:
        return None
    if bundle is not None and repeats_unavailable(bundle):
        return "run_unvalidated"
    return "validate_first"

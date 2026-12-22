"""A pairing's run readiness: resolving the pairing, the report, a run's snapshot and
the re-check that validates the pairing again."""

from __future__ import annotations

import hashlib
from typing import Any, TypedDict, cast

import structlog
from django.core.cache import cache
from django.utils import timezone

from simulate.models import (
    AgentVersion,
    AgentVersionSetup,
    HarnessAgentVersionRuntime,
    HarnessAssembledBundle,
    HarnessEnvironmentVersion,
    HarnessSuiteVersion,
    HostedHarnessJob,
)
from simulate.selectors.runs import validation_jobs
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_readiness.catalogue import (
    AREAS,
    CATALOG_VERSION,
    CATALOGUE,
    RULES_VERSION,
    WORST_FIRST,
    AnswerView,
    AreaView,
    Pairing,
    PairingView,
    RowView,
    Status,
    VersionRef,
    WorkerBoundaryView,
)
from simulate.services.harness_readiness.evidence import (
    Evidence,
    agent_tools,
    certified,
    keep_certification_files,
    pair_bundle,
    read_evidence,
    recent_runs,
)
from simulate.services.harness_readiness.rules import (
    answer,
    failed_actions,
    pair_failed_fix,
    rows,
    worst,
)
from simulate.services.harness_readiness.workers import (
    blocked_count,
    recent_calls,
    worker_boundaries,
)
from simulate.services.harness_usage import require_harness_authoring
from simulate.services.harness_versioning import validation
from simulate.services.harness_versioning.assembly import (
    PROVIDER_LAUNCH_NOTES,
    current_harness_version,
)
from simulate.services.harness_versioning.read import (
    agent_in_lineage,
    require_versioning,
    version_refs,
)
from simulate.services.hosted_harness import (
    PICK_DISCARDED,
    PICK_OUT_OF_LINEAGE,
    HostedHarnessError,
    agent_version_pickable,
    load_ids,
    not_pickable,
    pin_ids,
    require_active_pick,
)

logger = structlog.get_logger(__name__)
# A report is read again at most this often while nothing it is read from changes.
REPORT_TTL_SECONDS = 60


class ReadinessReport(TypedDict):
    pairing: PairingView
    validation: validation.ValidationView
    answer: AnswerView
    areas: list[AreaView]
    rows: list[RowView]
    # One row per declared worker: which of its tools the world holds it to. Never Supported.
    workers: list[WorkerBoundaryView]
    counts: dict[Status, int]
    # Blocked rows plus blocked workers; not a failed check that names no row.
    blockers: int
    catalog_version: str
    rules_version: str
    computed_at: str


def resolve_pairing(
    environment: HostedHarnessJob,
    *,
    agent_version_id: Any = None,
    environment_version_id: Any = None,
    suite_version_id: Any = None,
) -> Pairing:
    """The pairing these ids name; an absent id is the environment's default.

    Unlike a run's picks, an agent version whose preflight failed or has not finished
    is resolved: readiness reads it as its start being Blocked.

    Raises:
        HostedHarnessError: 404 ``versioning_disabled`` when the environment has no
            versions to pair; 404 ``readiness_not_applicable`` for one started from a
            prebuilt one, whose runs play sealed releases; 422 ``version_not_pickable`` for a version that is not
            one of this environment's.
    """
    from simulate.services.harness_releases import composition_of

    require_versioning()
    if composition_of(environment) is not None:
        # Its runs play sealed releases, proved when they were sealed, and are never
        # assembled from versions: there is no pairing to check.
        raise HostedHarnessError(
            "readiness_not_applicable",
            "This environment runs a ready release, whose scenarios were proved when it"
            " was sealed.",
            status_code=404,
        )
    if (
        environment.environment_version_id is None
        or environment.suite_version_id is None
    ):
        raise HostedHarnessError(
            "versioning_disabled",
            "this environment has no versions yet",
            status_code=404,
        )
    defaults = pin_ids(environment)
    picked = (agent_version_id, environment_version_id, suite_version_id)
    ids = tuple(pick or default for pick, default in zip(picked, defaults, strict=True))
    require_active_pick(environment, "environment", ids[1], defaults[1])
    require_active_pick(environment, "suite", ids[2], defaults[2])
    if ids[0] and str(ids[0]) != str(defaults[0]):
        require_environments_agent(environment, ids[0])
    agent_version, environment_version, suite_version, runtime = load_ids(
        environment, ids
    )
    return Pairing(
        environment=environment,
        agent_version=agent_version,
        environment_version=environment_version,
        suite_version=suite_version,
        runtime=runtime,
    )


def require_environments_agent(environment: HostedHarnessJob, agent_id: Any) -> None:
    """Refuse an agent version that is not this environment's, or that was discarded; unlike a run's pick, one
    whose check failed or has not finished is this environment's."""
    discarded = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        agent_version_id=agent_id,
        preflight_status=HarnessAgentVersionRuntime.PreflightStatus.DISCARDED,
    ).exists()
    if discarded or not agent_in_lineage(environment, agent_id):
        # Discarded only for a version of this environment's own; read on refusal.
        own = discarded and agent_in_lineage(environment, agent_id)
        raise not_pickable(
            "agent",
            job_id=environment.id,
            reason=PICK_DISCARDED if own else PICK_OUT_OF_LINEAGE,
        )


def _validation(
    pairing: Pairing,
    bundle: HarnessAssembledBundle | None,
    *,
    audience: str = "customer",
) -> validation.ValidationView:
    """Where the pairing's validation stands; a ready or failed bundle reads so even
    where validation cannot run now. Only a validation's failed check fails a pairing,
    as the run gate reads it: a bundle an ordinary run failed reads ``retry``. A live
    check reads ``validating`` first, as the gate refuses it, even on a certified
    bundle whose agent's tools are being read."""
    job = (
        HostedHarnessJob.no_workspace_objects.filter(
            validation_jobs(), assembled_bundle_id=bundle.id
        )
        .order_by("-created_at")
        .first()
        if bundle is not None
        else None
    )
    error = (bundle.error or {}) if bundle is not None else {}
    failed = bundle is not None and bundle.state == HarnessAssembledBundle.State.FAILED
    if bundle is not None and validation.live_validation(bundle.id) is not None:
        state = "validating"
    elif certified(bundle):
        state = "ready"
    elif validation.failed_check(bundle):
        state = "failed"
    elif failed:
        state = "retry"
    elif (error.get("last_attempt") or {}).get("code") == validation.CHECK_UNAVAILABLE:
        state = "check_unavailable"
    elif pairing.agent_version is None or not validation.can_validate(
        pairing.environment, pairing.agent_version.id
    ):
        state = "unavailable"
    elif error.get("last_attempt"):
        state = "retry"
    else:
        state = "not_run"
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_sentence_for_failure,
    )

    customer_view = attribution_enabled() and audience != "staff"
    shown: dict[str, Any] | None = None
    if state == "failed":
        shown = {"code": error.get("code"), "reason": validation.failed_reason(error)}
        if error.get("excerpt"):
            if customer_view:
                # L11: customers get the C4 sentence; the sandbox failure-record prefix
                # and raw ALK text are staff-only.
                shown["excerpt"] = error.get(
                    "public_message"
                ) or public_sentence_for_failure(error)
            else:
                # What the sandbox's failure record reported, labelled as such: shown, never trusted.
                shown["excerpt"] = error["excerpt"]
        if "failed_actions" in error:
            shown["failed_actions"] = error["failed_actions"]
        if not failed_actions(bundle):
            shown["fix"] = pair_failed_fix(pairing, recheckable=_recheckable(pairing))
    elif state == "check_unavailable":
        shown = {
            "code": validation.CHECK_UNAVAILABLE,
            "reason": (
                validation.platform_failure_message(
                    (error.get("last_attempt") or {}).get("cause")
                )
                if customer_view
                else validation.UNAVAILABLE_REASON
            ),
        }
    elif state == "retry":
        shown = {
            "code": (error.get("last_attempt") or {}).get("code", error.get("code"))
        }
    metadata = ((job.payload or {}).get("metadata") or {}) if job else {}
    return {
        "state": state,
        "job_id": str(job.id) if job is not None else None,
        "purpose": metadata.get("validation_purpose"),
        "finished_at": (
            job.terminal_at.isoformat() if job and job.terminal_at else None
        ),
        "error": shown,
    }


def _recheckable(pairing: Pairing) -> bool:
    """Whether ``recheck`` can start a check of the pairing. The organization's usage
    limit, which ``recheck`` refuses on first, is not asked."""
    environment, agent = pairing.environment, pairing.agent_version
    return (
        agent is not None
        and validation.can_validate(environment, agent.id)
        and agent_version_pickable(environment, agent.id)
    )


def recheck(pairing: Pairing) -> validation.ValidationView:
    """Validate the pairing again; moves no default.

    A failed pairing is reset to pending first. ``unavailable`` when validation cannot
    run here, or the agent cannot start until its preflight passes.

    Raises:
        UsageLimitExceeded: the organization cannot spend on a build sandbox, which a
            validation runs in; a pairing already certified starts none unless its
            agent version's tools are still to be read or an earlier harness made
            its certificate.
    """
    agent = pairing.agent_version
    bundle = pair_bundle(pairing)
    if (
        not certified(bundle)
        or validation.recertifies(bundle)
        or (
            agent is not None
            and validation.needs_reading(
                pairing.environment, agent, pairing.environment_version, pairing.runtime
            )
        )
    ):
        require_harness_authoring(str(pairing.environment.organization_id))
    if bundle is not None and certified(bundle) and bundle.object_key:
        # A recheck is a write: an older bundle keeps its certification files here, so the
        # readiness read never writes.
        keep_certification_files(bundle, bundle.object_key)
    started = (
        validation.start_validation(
            pairing.environment,
            agent,
            pairing.environment_version,
            pairing.suite_version,
            purpose="recheck",
        )
        if agent is not None and agent_version_pickable(pairing.environment, agent.id)
        else None
    )
    if started is None:
        return {
            "state": "unavailable",
            "job_id": None,
            "purpose": "recheck",
            "finished_at": None,
            "error": None,
        }
    return started.as_view()


def readiness_report(
    pairing: Pairing,
    *,
    bundle: HarnessAssembledBundle | None = None,
    evidence: Evidence | None = None,
    audience: str = "customer",
) -> ReadinessReport:
    """The pairing's readiness, computed now from its evidence. Writes nothing.

    ``bundle`` is the pairing's bundle when the caller holds it already (a run's own);
    otherwise it is looked up as a run of the pairing would. ``evidence`` is the
    pairing's evidence when the caller has read it already, so it is read once.
    """
    bundle = bundle or pair_bundle(pairing)
    key = _report_key(pairing, bundle, audience=audience)
    cached: ReadinessReport | None = cache.get(key)
    if cached is not None:
        return cached
    report = (
        _computed_report(pairing, bundle, evidence)
        if audience == "customer"
        else _computed_report(pairing, bundle, evidence, audience=audience)
    )
    # An unreadable archive is tried again on the next read, not remembered.
    if not report["pairing"]["evidence_unreadable"]:
        cache.set(key, report, timeout=REPORT_TTL_SECONDS)
    return report


def evidence_revision(
    pairing: Pairing, bundle: HarnessAssembledBundle | None = None
) -> str:
    """A token that changes whenever an input that decides which cases a run holds
    back does: the versions and their side row, the bundle and its latest check, the
    agent's setup, the proofs, archived scenarios and the harness version. Unlike the
    report's cache key it leaves out the agent's newest job, so another Run of the
    pairing being created or saving its state does not change it. Database reads
    only, so it can be checked under a lock."""
    parts = _decisive_parts(pairing, bundle or pair_bundle(pairing))
    return (
        "harness-readiness-revision:" + hashlib.sha256(repr(parts).encode()).hexdigest()
    )


def _report_key(
    pairing: Pairing,
    bundle: HarnessAssembledBundle | None,
    *,
    audience: str = "customer",
) -> str:
    """What a report is read from: the inputs that decide hold-back and the agent's
    newest job of this environment (its runs and Stops). Any change reads the report
    again."""
    from simulate.services.harness_failure_attribution import attribution_enabled

    agent_id = getattr(pairing.agent_version, "id", None)
    newest = (
        HostedHarnessJob.no_workspace_objects.filter(
            environment_id=pairing.environment.id, agent_version_id=agent_id
        )
        .order_by("-updated_at")
        .values_list("id", "updated_at")
        .first()
    )
    row = (bundle.id, bundle.state, bundle.updated_at) if bundle is not None else None
    parts = (
        *_decisive_parts(pairing, bundle),
        row,
        newest,
        audience,
        attribution_enabled(),
    )
    return (
        "harness-readiness-report:" + hashlib.sha256(repr(parts).encode()).hexdigest()
    )


# What a run's launch notes on a certified bundle's certificate about the archive
# it already holds (whether it has the cast, the agent source it was built from);
# readiness never reads them.
_LAUNCH_NOTES = frozenset(
    {"predates_cast", "sealed_cast", "source_digest", *PROVIDER_LAUNCH_NOTES}
)


def _bundle_term(bundle: HarnessAssembledBundle | None) -> tuple[Any, ...]:
    """What of the pairing's bundle decides hold-back: its state, and when certified
    its archive and certificate, its error and warnings. Not when its row was written:
    a run's launch notes what the archive holds without changing it, and a row a run
    creates pending reads as no row, uncertified. Readiness reads an uncertified row's
    certificate nowhere."""
    if bundle is None:
        return (str(HarnessAssembledBundle.State.PENDING), None, None, None)
    archive = None
    if certified(bundle):
        certificate = {
            key: value
            for key, value in (bundle.certificate or {}).items()
            if key not in _LAUNCH_NOTES
        }
        archive = (bundle.object_key, canonical_digest(certificate))
    return (
        str(bundle.state),
        archive,
        canonical_digest(bundle.error) if bundle.error else None,
        canonical_digest(bundle.warnings) if bundle.warnings else None,
    )


def _decisive_parts(
    pairing: Pairing, bundle: HarnessAssembledBundle | None
) -> tuple[Any, ...]:
    """The versions and their side row, what of the bundle decides hold-back and its
    latest check, the agent's stored document, the proofs, archived scenarios and the
    harness version."""
    agent_id = getattr(pairing.agent_version, "id", None)
    check = (
        HostedHarnessJob.no_workspace_objects.filter(
            validation_jobs(), assembled_bundle_id=bundle.id
        )
        .order_by("-created_at")
        .values_list("id", "state", "updated_at")
        .first()
        if bundle is not None
        else None
    )
    setup = (
        AgentVersionSetup.no_workspace_objects.filter(agent_version_id=agent_id)
        .values_list("id", "setup_hash", "status")
        .first()
    )
    from django.db.models import Max

    from simulate.models import HarnessSuiteValidation, HostedHarnessScenario

    # A validation or an archive between reading readiness and starting the run changes the key.
    proved = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version_id=pairing.suite_version.id,
            environment_version_id=pairing.environment_version.id,
        )
        .values_list("updated_at", flat=True)
        .first()
    )
    archived = HostedHarnessScenario.no_workspace_objects.filter(
        job_id=pairing.environment.id
    ).aggregate(newest=Max("archived_at"))["newest"]
    return (
        RULES_VERSION,
        pairing.environment.id,
        agent_id,
        pairing.environment_version.id,
        canonical_digest(pairing.environment_version.documents or {}),
        pairing.suite_version.id,
        pairing.suite_version.certify_hash,
        (pairing.suite_version.documents or {}).get("authoring_revisions"),
        getattr(pairing.runtime, "id", None),
        getattr(pairing.runtime, "updated_at", None),
        getattr(pairing.runtime, "preflight_status", None),
        _bundle_term(bundle),
        check,
        setup,
        proved,
        archived,
        # A newer harness makes every certificate made before it Stale.
        current_harness_version(pairing.environment.organization_id),
    )


def _computed_report(
    pairing: Pairing,
    bundle: HarnessAssembledBundle | None,
    evidence: Evidence | None = None,
    *,
    audience: str = "customer",
) -> ReadinessReport:
    if evidence is None:
        evidence = read_evidence(pairing, bundle)
    tools = agent_tools(pairing)
    runs = recent_runs(pairing)
    found = rows(
        pairing,
        evidence,
        bundle,
        agent_tools=tools,
        runs=runs,
        audience=audience,
    )
    view = _validation(pairing, bundle, audience=audience)
    refs = version_refs(
        pairing.agent_version, pairing.environment_version, pairing.suite_version
    )
    by_id = {row["id"]: row for row in found}
    areas: list[AreaView] = [
        {
            "id": area,
            "status": worst(by_id[one.id]["status"] for one in members),
            "rows": [one.id for one in members],
        }
        for area in AREAS
        if (members := [one for one in CATALOGUE if one.area == area])
    ]
    counts: dict[Status, int] = dict.fromkeys(WORST_FIRST, 0)
    for row in found:
        counts[row["status"]] += 1
    workers = worker_boundaries(pairing, evidence, recent_calls(runs))
    blocked_workers = blocked_count(workers)
    return {
        "pairing": {
            "agent_version": cast("VersionRef | None", refs["agent"]),
            "environment_version": cast("VersionRef | None", refs["environment"]),
            "suite_version": cast("VersionRef | None", refs["suite"]),
            "evidence": evidence.source,
            "agent_tools": {"read": tools is not None, "count": len(tools or [])},
            "evidence_unreadable": evidence.unreadable,
        },
        "validation": view,
        "answer": answer(
            found,
            validating=view["state"] == "validating",
            failed=view["state"] == "failed",
            named=bool(failed_actions(bundle)),
            blocked_workers=blocked_workers,
        ),
        "areas": areas,
        "rows": found,
        "workers": workers,
        "counts": counts,
        "blockers": counts["blocked"] + blocked_workers,
        "catalog_version": CATALOG_VERSION,
        "rules_version": RULES_VERSION,
        "computed_at": timezone.now().isoformat(),
    }


def snapshot_as_read(snapshot: Any) -> Any:
    """A run's kept report as the report reads now: one kept before workers were read has none, and counts only
    its blocked rows as blockers."""
    if not isinstance(snapshot, dict):
        return snapshot
    filled = dict(snapshot)
    if "workers" not in filled:
        filled["workers"] = []
    if "blockers" not in filled:
        filled["blockers"] = (filled.get("counts") or {}).get("blocked", 0)
    return filled


def store_run_snapshot(
    run_id: Any,
    environment: HostedHarnessJob,
    *,
    agent_version: AgentVersion | None,
    environment_version: HarnessEnvironmentVersion,
    suite_version: HarnessSuiteVersion,
    runtime: HarnessAgentVersionRuntime | None,
    bundle: HarnessAssembledBundle | None,
) -> None:
    """Keep on a new run the readiness of the versions and bundle it is pinned to.

    Best effort, and called once the run is committed, outside any lock: reading the
    evidence may download an archive, and a run whose snapshot cannot be read keeps
    none rather than failing.
    """
    try:
        snapshot = readiness_report(
            Pairing(
                environment=environment,
                agent_version=agent_version,
                environment_version=environment_version,
                suite_version=suite_version,
                runtime=runtime,
            ),
            bundle=bundle,
        )
        HostedHarnessJob.no_workspace_objects.filter(id=run_id).update(
            capability_snapshot=snapshot
        )
    except Exception:
        logger.exception("harness_run_snapshot_failed", run_id=str(run_id))

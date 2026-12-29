from __future__ import annotations

import copy
import hashlib
import json
import re
import uuid
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from simulate.models import HarnessAgentVersionRuntime, HostedHarnessJob
from simulate.services.harness_design_contract import (
    MAX_RULE_CHARS,
    apply_edits_to_contract,
    build_proposal,
    detect_untestable_rules,
    merge_untestable_rules,
    normalize_untestable_rule,
    require_use_case_kept,
)
from simulate.services.hosted_harness import BUILD_PIN_KEY, HostedHarnessError

if TYPE_CHECKING:
    from accounts.models.user import User

logger = structlog.get_logger(__name__)

REVIEW_KEY = "design_review"
AWAITING_APPROVAL = "awaiting_approval"
APPROVED = "approved"
DISCARDED = "discarded"
STATUSES = (AWAITING_APPROVAL, APPROVED, DISCARDED)
AWAITING_STAGE = "awaiting_approval"
DISCARD_REASON = "design_discarded"

OPS = ("remove", "edit", "add")
COLLECTIONS = {
    "table": "tables",
    "tool": "tools",
    "rule": "rules",
    "use_case": "use_cases",
}
READING = "reading"
READING_STAGE = "understanding_agent"
READING_FAILED = "reading_failed"
READING_TIMED_OUT = "reading_timed_out"
# The design names an agent version outside the environment's organization and
# workspace; reading it again cannot help.
AGENT_VERSION_UNAVAILABLE = "agent_version_unavailable"
SourceKind = HarnessAgentVersionRuntime.SourceKind
_CODE_SOURCES = (SourceKind.GITHUB, SourceKind.ARCHIVE)
_CONFIGURED_SOURCES = (SourceKind.PHONE, SourceKind.LIVEKIT)
_PROVIDER_CONNECTORS = frozenset({"vapi", "retell", "retell_chat"})
_UNREVIEWED_MODES = frozenset({"provider_import"})


def _switched_on() -> bool:
    return bool(
        getattr(settings, "HARNESS_DESIGN_REVIEW_ENABLED", False)
        and getattr(settings, "HARNESS_SEED_CONTRACT_ENABLED", False)
        and getattr(settings, "ALK_HOSTED_BUILDER_SESSION", True)
    )


def reviewable(source_kind: str, connector: str, mode: str = "") -> bool:
    if mode in _UNREVIEWED_MODES:
        return False
    if source_kind in _CODE_SOURCES:
        return True
    if not getattr(settings, "HARNESS_HOSTED_DESIGN_REVIEW_ENABLED", False):
        return False
    return source_kind in _CONFIGURED_SOURCES or (
        source_kind == SourceKind.PROVIDER and connector in _PROVIDER_CONNECTORS
    )


def _agent_of(runtime: HarnessAgentVersionRuntime) -> tuple[str, str]:
    payload = getattr(runtime, "agent_payload", None) or {}
    source = getattr(runtime, "source", None) or {}
    return (
        str(payload.get("connector") or source.get("provider") or ""),
        str(payload.get("mode") or ""),
    )


def review_applies(
    runtime: HarnessAgentVersionRuntime | None,
    payload: dict[str, Any] | None = None,
) -> bool:
    """A design is reviewed only where the build can start from it, so an approved
    change always reaches the sandbox. A build ``payload`` in an unreviewed mode (a
    clone of a connected agent) is never reviewed, whatever its version stores."""
    return bool(
        _switched_on()
        and runtime is not None
        and not unreviewed_build(payload)
        and reviewable(runtime.source_kind, *_agent_of(runtime))
    )


def unreviewed_build(payload: dict[str, Any] | None) -> bool:
    """Whether a build's own mode is never reviewed."""
    return str(((payload or {}).get("agent") or {}).get("mode") or "") in (
        _UNREVIEWED_MODES
    )


def review_wanted(
    payload: dict[str, Any], runtime: HarnessAgentVersionRuntime | None
) -> bool:
    if runtime is not None:
        return review_applies(runtime, payload)
    if not _switched_on():
        return False
    from simulate.services.harness_versioning.backfill import legacy_source

    agent = payload.get("agent") or {}
    kind, _facts = legacy_source(payload)
    return reviewable(
        str(kind), str(agent.get("connector") or ""), str(agent.get("mode") or "")
    )


def review_contract_for(
    runtime: HarnessAgentVersionRuntime | None,
) -> dict[str, Any] | None:
    if runtime is None or not review_applies(runtime):
        return None
    from simulate.services.agent_contracts import stored_read_contract

    return stored_read_contract(runtime.agent_version_id)


def stored_review(job: HostedHarnessJob) -> dict[str, Any] | None:
    review = ((job.payload or {}).get("metadata") or {}).get(REVIEW_KEY)
    return review if isinstance(review, dict) else None


def awaiting_design_approval(job: HostedHarnessJob) -> bool:
    review = stored_review(job)
    return review is not None and review.get("status") == AWAITING_APPROVAL


def design_review_pending(job: HostedHarnessJob) -> bool:
    review = stored_review(job)
    return review is not None and review.get("status") in (READING, AWAITING_APPROVAL)


def design_unapproved(job: HostedHarnessJob) -> bool:
    review = stored_review(job)
    return review is not None and review.get("status") != APPROVED


def approved_contract_key(job: HostedHarnessJob) -> str:
    """The stored contract an approved, changed design builds from, or ""."""
    review = stored_review(job)
    if review is None or review.get("status") != APPROVED:
        return ""
    return _environment_key(job, review.get("approved_contract_key"))


def approved_seed_key(job: HostedHarnessJob) -> str:
    review = stored_review(job)
    if review is None or review.get("status") != APPROVED:
        return ""
    approved = review.get("approved_seed_key") or review.get("approved_contract_key")
    if approved:
        return _environment_key(job, approved)
    return _own_reviewed_key(job, review)


def _reviewed_key(review: dict[str, Any]) -> str:
    return str(
        review.get("reviewed_contract_key") or review.get("source_contract_key") or ""
    )


def _environment_key(job: HostedHarnessJob, key: Any) -> str:
    key = str(key or "")
    parts = key.split("/")
    own = (
        len(parts) == 4
        and parts[:3]
        == ["environment-contracts", str(job.organization_id), str(job.id)]
        and parts[3].endswith(".json")
    )
    return key if own else ""


def _own_reviewed_key(job: HostedHarnessJob, review: dict[str, Any]) -> str:
    key = _reviewed_key(review)
    parts = key.split("/")
    version_id = str(review.get("agent_version_id") or "")
    of_version = (
        bool(version_id)
        and len(parts) == 5
        and parts[:2] == ["agent-contracts", str(job.organization_id)]
        and parts[3] == version_id
        and parts[4].endswith(".json")
    )
    return key if of_version else _environment_key(job, key)


def _keep_reviewed_contract(
    job: HostedHarnessJob, contract: dict[str, Any], agent_version_id: Any
) -> str:
    if not agent_version_id:
        return ""
    from simulate.services.agent_contracts import store_environment_contract

    return (
        store_environment_contract(
            organization_id=job.organization_id,
            environment_id=job.id,
            contract=contract,
        )
        or ""
    )


def _write(job: HostedHarnessJob, review: dict[str, Any]) -> None:
    payload = dict(job.payload or {})
    payload["metadata"] = {**(payload.get("metadata") or {}), REVIEW_KEY: review}
    job.payload = payload


def close_open_review(job: HostedHarnessJob) -> bool:
    """Mark a design still waiting for approval as discarded on ``job``, unsaved;
    whether it was open."""
    review = stored_review(job)
    if review is None or review.get("status") not in (AWAITING_APPROVAL, READING):
        return False
    _write(job, {**review, "status": DISCARDED})
    return True


def create_design_review(
    job: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime,
    contract: dict[str, Any],
) -> None:
    from simulate.services.agent_contracts import reading_digest, version_contract_key
    from simulate.services.harness_source_reviews import restart_build_review_window

    version_id = runtime.agent_version_id
    _write(
        job,
        {
            "status": AWAITING_APPROVAL,
            "agent_version_id": str(version_id) if version_id else None,
            "source_contract_key": (
                version_contract_key(version_id) if version_id else ""
            ),
            "reviewed_contract_key": _keep_reviewed_contract(job, contract, version_id),
            "source_reading": reading_digest(contract),
            "proposal": build_proposal(
                contract,
                job.scenario_count,
                source_kind=((job.payload or {}).get("source") or {}).get("kind"),
            ),
            "edits": [],
            "created_at": timezone.now().isoformat(),
            "approved_by": None,
            "approved_at": None,
            "approved_contract_key": "",
            "approved_seed_key": "",
        },
    )
    job.current_stage = AWAITING_STAGE
    job.save(update_fields=["payload", "current_stage", "updated_at"])
    restart_build_review_window(job)


def begin_design_review(
    job: HostedHarnessJob,
    runtime: HarnessAgentVersionRuntime | None,
    contract: dict[str, Any] | None,
) -> None:
    from simulate.services.agent_contracts import stored_read_contract
    from simulate.services.harness_agent_versions import _side_row

    if contract is None or runtime is None:
        contract = None
        if runtime is None or not getattr(runtime, "agent_version_id", None):
            named = str(
                ((job.payload or {}).get("metadata") or {}).get("agent_version_id")
                or ""
            )
            if named and job.agent_version_id and named != str(job.agent_version_id):
                # The build named a version it couldn't find: read that one or
                # none, never the job's own in its place.
                _close_reading(
                    job,
                    {"agent_version_id": named},
                    code="version_not_readable",
                    message=(
                        "The agent version this build names couldn't be read. "
                        "Pick the version again, or another version, and build again."
                    ),
                    retryable=False,
                )
                return
            runtime = _side_row(job.agent_version_id) if job.agent_version_id else None
        if runtime is None or not review_applies(runtime, job.payload):
            job.state = HostedHarnessJob.State.QUEUED
            job.current_stage = "queued"
            job.save(update_fields=["state", "current_stage", "updated_at"])
            return
    try:
        _build_as_read(job, runtime)
    except HostedHarnessError as exc:
        _close_reading(
            job,
            {"agent_version_id": str(runtime.agent_version_id)},
            code=exc.code,
            message=exc.message,
            retryable=exc.retryable,
        )
        return
    if contract is None:
        contract = stored_read_contract(runtime.agent_version_id)
    if contract is not None:
        create_design_review(job, runtime, contract)
        return
    _write(
        job,
        {
            "status": READING,
            "agent_version_id": str(runtime.agent_version_id),
            "created_at": timezone.now().isoformat(),
        },
    )
    job.current_stage = READING_STAGE
    job.save(update_fields=["payload", "current_stage", "updated_at"])
    job_id = str(job.id)
    transaction.on_commit(lambda: _start_reading(job_id))


def _pins_a_profile(runtime: HarnessAgentVersionRuntime) -> bool:
    from simulate.services.agent_reading_sandbox import _has_document

    return bool(
        (runtime.source or {}).get("profile_digest")
        or _has_document(runtime.agent_version_id)
    )


def refreshed_agent(
    runtime: HarnessAgentVersionRuntime | None,
) -> HarnessAgentVersionRuntime | None:
    from simulate.services.harness_agent_versions import recorded_at_build

    # A row recorded by a build only is never synced: a build never syncs the agent,
    # and a version made from that row would take the agent as connected.
    if (
        runtime is None
        or getattr(runtime, "source_kind", None) != SourceKind.PROVIDER
        or recorded_at_build(runtime)
        or not _pins_a_profile(runtime)
    ):
        return runtime
    from simulate.services.agent_versions import provider_sync
    from simulate.services.harness_agent_versions import _side_row

    try:
        version = provider_sync(
            runtime.agent_definition,
            runtime.agent_version,
            dict(runtime.source or {}),
            read=False,
        )
    except HostedHarnessError as exc:
        logger.warning(
            "design_review_agent_not_refreshed",
            agent_version_id=str(runtime.agent_version_id),
            code=exc.code,
            exc_info=True,
        )
        return runtime
    if version.id == runtime.agent_version_id:
        return runtime
    current: HarnessAgentVersionRuntime | None = _side_row(version.id)
    if current is None:
        return runtime
    logger.info(
        "design_review_agent_refreshed",
        pinned_version_id=str(runtime.agent_version_id),
        agent_version_id=str(current.agent_version_id),
    )
    return current


def move_build_to(job: HostedHarnessJob, runtime: HarnessAgentVersionRuntime) -> None:
    from simulate.services.harness_agent_versions import (
        ADMITTED_VERSION_KEY,
        Status,
        mirror_default_status,
    )

    metadata = dict((job.payload or {}).get("metadata") or {})
    metadata[BUILD_PIN_KEY] = str(runtime.agent_version_id)
    # The version reviewed and built is the one the job says it was admitted with.
    for key in ("agent_version_id", ADMITTED_VERSION_KEY):
        if metadata.get(key):
            metadata[key] = str(runtime.agent_version_id)
    job.agent_version = runtime.agent_version
    job.payload = {**(job.payload or {}), "metadata": metadata}
    job.save(update_fields=["agent_version", "payload", "updated_at"])
    if runtime.preflight_status in (Status.PASSED, Status.LEGACY):
        mirror_default_status(runtime.agent_version)


def carry_design_to(job: HostedHarnessJob, runtime: HarnessAgentVersionRuntime) -> bool:
    from simulate.services.agent_contracts import (
        reading_digest,
        stored_read_contract,
        version_contract_key,
    )

    review = stored_review(job)
    if review is None or review.get("status") != APPROVED:
        return False
    version_id = runtime.agent_version_id
    if str(review.get("agent_version_id") or "") == str(version_id):
        return False
    contract = stored_read_contract(version_id)
    _write(
        job,
        {
            **review,
            "agent_version_id": str(version_id),
            "source_contract_key": version_contract_key(version_id),
            "source_reading": (
                reading_digest(contract)
                if contract is not None
                else review.get("source_reading")
            ),
            "carried_from_agent_version_id": review.get("agent_version_id"),
        },
    )
    job.save(update_fields=["payload", "updated_at"])
    return True


def read_design_again(
    job: HostedHarnessJob, runtime: HarnessAgentVersionRuntime
) -> None:
    _build_as_read(job, runtime)
    _write(
        job,
        {
            "status": READING,
            "agent_version_id": str(runtime.agent_version_id),
            "created_at": timezone.now().isoformat(),
        },
    )
    job.state = HostedHarnessJob.State.RECEIVED
    job.current_stage = READING_STAGE
    job.failure = None
    job.terminal_at = None
    job.cancel_requested_at = None
    job.cancel_reason = None
    job.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "failure",
            "terminal_at",
            "cancel_requested_at",
            "cancel_reason",
            "updated_at",
        ]
    )
    job_id = str(job.id)
    transaction.on_commit(lambda: _start_reading(job_id))


def _build_as_read(job: HostedHarnessJob, runtime: HarnessAgentVersionRuntime) -> None:
    from simulate.services.agent_reading_sandbox import hosted_reading_agent

    agent = (job.payload or {}).get("agent")
    if not isinstance(agent, dict):
        return
    matched = hosted_reading_agent(runtime, agent)
    if matched != agent:
        job.payload["agent"] = matched
        job.save(update_fields=["payload", "updated_at"])


def _start_reading(job_id: str) -> None:
    from simulate.tasks.harness_agent_versions import schedule_design_reading

    try:
        schedule_design_reading(job_id)
    except Exception:
        logger.warning(
            "design_reading_not_started", environment_id=job_id, exc_info=True
        )
        fail_design_reading(
            job_id,
            code="scheduler_unavailable",
            message="Reading the agent couldn't start. Build again.",
            retryable=True,
        )


def _waiting_on_reading(job_id: str) -> tuple[HostedHarnessJob, dict[str, Any]] | None:
    job = (
        HostedHarnessJob.no_workspace_objects.select_for_update()
        .filter(id=job_id)
        .first()
    )
    review = stored_review(job) if job is not None else None
    if (
        job is None
        or review is None
        or review.get("status") != READING
        or job.state != HostedHarnessJob.State.RECEIVED
    ):
        return None
    return job, review


def reading_version_id(job_id: str) -> str | None:
    with transaction.atomic():
        waiting = _waiting_on_reading(job_id)
    if waiting is None:
        return None
    return str(waiting[1].get("agent_version_id") or "") or None


def any_reading_waiting(version_id: str, *, job_id: str) -> bool:
    """True while ``job_id`` or any sibling build in its organization is still
    waiting on an agent reading for ``version_id``."""
    if reading_version_id(job_id) == str(version_id):
        return True
    org_id = (
        HostedHarnessJob.no_workspace_objects.filter(id=job_id)
        .values_list("organization_id", flat=True)
        .first()
    )
    if org_id is None:
        return False
    return bool(_readings_of([str(version_id)], {str(org_id)}).exists())


def _readings_of(version_ids: list[str], organization_ids: set[str]):
    return (
        HostedHarnessJob.no_workspace_objects.filter(
            organization_id__in=organization_ids,
            state=HostedHarnessJob.State.RECEIVED,
            deleted=False,
            payload__metadata__design_review__status=READING,
            payload__metadata__design_review__agent_version_id__in=version_ids,
        )
        .select_related("workspace")
        .order_by("created_at")
    )


def _workspaces_of(workspace_ids: set[str]) -> dict[str, Any]:
    from accounts.models import Workspace

    if not workspace_ids:
        return {}
    return {
        str(workspace.id): workspace
        for workspace in Workspace.no_workspace_objects.filter(pk__in=workspace_ids)
    }


def _reader(
    job: HostedHarnessJob, workspace_id: Any, workspace: Any
) -> dict[str, str | None]:
    from simulate.services.harness_environment import environment_name

    if workspace_id is None:
        in_scope = job.workspace_id is None
    elif workspace is None:
        in_scope = False
    elif workspace.organization_id != job.organization_id:
        in_scope = False
    else:
        job_workspace = job.workspace
        in_scope = job.workspace_id == workspace.id or (
            workspace.is_default
            and (
                job_workspace is None
                or (
                    job_workspace.is_default
                    and job_workspace.organization_id == job.organization_id
                )
            )
        )
    if not in_scope:
        return {"id": None, "name": None}
    return {"id": str(job.id), "name": environment_name(job)}


def reading_environment(
    version_id: Any,
    *,
    organization_id: Any,
    workspace_id: Any,
    exclude_job_id: Any = None,
) -> dict[str, str | None] | None:
    """The environment of the version's own organization still reading this
    version, if one is, named only when it is in the version's workspace."""
    jobs = _readings_of([str(version_id)], {str(organization_id)})
    if exclude_job_id is not None:
        jobs = jobs.exclude(id=exclude_job_id)
    jobs = list(jobs)
    if not jobs:
        return None
    workspaces = _workspaces_of({str(workspace_id)} if workspace_id else set())
    workspace = workspaces.get(str(workspace_id))
    readers = [_reader(job, workspace_id, workspace) for job in jobs]
    return next((reader for reader in readers if reader["id"]), readers[0])


def reading_environments(versions: list[Any]) -> dict[str, dict[str, str | None]]:
    """For each of these versions an environment of its own organization is still
    reading, that environment, named only when it is in the version's workspace."""
    found: dict[str, dict[str, str | None]] = {}
    owners = {str(version.id): version for version in versions}
    if not owners:
        return found
    jobs = list(
        _readings_of(
            list(owners), {str(version.organization_id) for version in versions}
        )
    )
    if not jobs:
        return found
    workspaces = _workspaces_of(
        {str(version.workspace_id) for version in versions if version.workspace_id}
    )
    for job in jobs:
        version_id = str(
            ((job.payload or {}).get("metadata") or {})
            .get(REVIEW_KEY, {})
            .get("agent_version_id")
        )
        version = owners.get(version_id)
        if version is None or str(version.organization_id) != str(job.organization_id):
            continue
        if (found.get(version_id) or {}).get("id"):
            continue
        found[version_id] = _reader(
            job,
            version.workspace_id,
            workspaces.get(str(version.workspace_id)),
        )
    return found


def _mark_auto_created_version_failed(
    job: HostedHarnessJob,
    review: dict[str, Any],
    *,
    code: str,
    message: str,
    retryable: bool,
    now: datetime,
) -> None:
    """When reading fails on an environment's auto-created AgentVersion, mark
    its runtime preflight_status FAILED and record the failure in
    preflight_report['reading'] so check_failure surfaces it."""
    if code in ("version_not_readable", AGENT_VERSION_UNAVAILABLE):
        return
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import _side_row
    from simulate.utils.websocket_notifications import schedule_agent_runtime_update

    version_id = review.get("agent_version_id") or job.agent_version_id
    if not version_id:
        return
    runtime = _side_row(version_id, job=job, lock=True)
    if runtime is None:
        return
    payload = runtime.agent_payload or {}
    if payload.get("definition_owner") != "environment":
        return
    if payload.get("created_for_environment") != str(job.id):
        return
    status_enum = HarnessAgentVersionRuntime.PreflightStatus
    if runtime.preflight_status not in (status_enum.PASSED, status_enum.PENDING):
        return
    report = {
        **(runtime.preflight_report or {}),
        "error": code,
        "reading": {
            **((runtime.preflight_report or {}).get("reading") or {}),
            "status": "failed",
            "code": code,
            "message": message[:2000],
            "retryable": retryable,
        },
    }
    updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        id=runtime.id
    ).update(
        preflight_status=status_enum.FAILED,
        preflight_report=report,
        preflighted_at=now,
        updated_at=now,
    )
    if updated:
        schedule_agent_runtime_update(runtime, state=status_enum.FAILED)


def _clear_auto_created_version_reading_failure(
    job: HostedHarnessJob, review: dict[str, Any]
) -> None:
    """Restore an auto-created AgentVersion's preflight_status to PASSED when
    the environment build reopens reading on retry."""
    from simulate.models import HarnessAgentVersionRuntime
    from simulate.services.harness_agent_versions import _side_row
    from simulate.utils.websocket_notifications import schedule_agent_runtime_update

    version_id = review.get("agent_version_id") or job.agent_version_id
    if not version_id:
        return
    runtime = _side_row(version_id, job=job, lock=True)
    if runtime is None:
        return
    payload = runtime.agent_payload or {}
    if payload.get("definition_owner") != "environment":
        return
    if payload.get("created_for_environment") != str(job.id):
        return
    status_enum = HarnessAgentVersionRuntime.PreflightStatus
    if runtime.preflight_status != status_enum.FAILED:
        return
    report = dict(runtime.preflight_report or {})
    report.pop("error", None)
    report.pop("reading", None)
    now = timezone.now()
    updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
        id=runtime.id
    ).update(
        preflight_status=status_enum.PASSED,
        preflight_report=report or None,
        preflighted_at=now,
        updated_at=now,
    )
    if updated:
        schedule_agent_runtime_update(runtime, state=status_enum.PASSED)


def _close_reading(
    job: HostedHarnessJob,
    review: dict[str, Any],
    *,
    code: str,
    message: str,
    retryable: bool,
) -> None:
    from simulate.services.harness_source_reviews import close_owner_review
    from simulate.services.hosted_harness import project_terminal_job_onto_run

    now = timezone.now()
    close_owner_review(job)
    _write(job, {**review, "status": READING_FAILED})
    job.state = HostedHarnessJob.State.FAILED
    job.current_stage = "failed"
    job.terminal_at = now
    job.failure = {
        "domain": "agent",
        "stage": READING_STAGE,
        "code": code,
        "message": message,
        "retryable": retryable,
    }
    job.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "terminal_at",
            "failure",
            "updated_at",
        ]
    )
    _mark_auto_created_version_failed(
        job,
        review,
        code=code,
        message=message,
        retryable=retryable,
        now=now,
    )
    from simulate.services.hosted_harness_key_retirement import (
        schedule_job_sandbox_key_retirement,
    )

    schedule_job_sandbox_key_retirement(job.id)
    project_terminal_job_onto_run(job, now)
    logger.info("design_reading_failed", environment_id=str(job.id), code=code)


def fail_design_reading(
    job_id: str,
    *,
    code: str,
    message: str,
    retryable: bool,
    started_before: datetime | None = None,
) -> bool:
    with transaction.atomic():
        waiting = _waiting_on_reading(job_id)
        if waiting is None or (
            started_before is not None
            and not _reading_started_before(waiting[1], started_before)
        ):
            return False
        _close_reading(*waiting, code=code, message=message, retryable=retryable)
    return True


def _reading_started_before(review: dict[str, Any], cutoff: datetime) -> bool:
    started = parse_datetime(str(review.get("created_at") or ""))
    return started is not None and started < cutoff


def fail_stale_reading(job: HostedHarnessJob) -> bool:
    review = stored_review(job)
    if (
        review is None
        or review.get("status") != READING
        or job.state != HostedHarnessJob.State.RECEIVED
    ):
        return False
    from simulate.models import SandboxSlot
    from simulate.services.sandbox_admission import has_fresh_waiting_slot
    from simulate.tasks.harness_agent_versions import DESIGN_READING_DEADLINE_SECONDS

    now = timezone.now()
    hard_cap_cutoff = now - timedelta(seconds=DESIGN_READING_DEADLINE_SECONDS * 4)
    if has_fresh_waiting_slot(
        SandboxSlot.Kind.AGENT_READING,
        owner_id_prefix=f"design:{job.id}:",
        now=now,
    ) and not _reading_started_before(review, hard_cap_cutoff):
        return False

    cutoff = now - timedelta(seconds=DESIGN_READING_DEADLINE_SECONDS)
    if not _reading_started_before(review, cutoff):
        return False
    failed = fail_design_reading(
        str(job.id),
        code=READING_TIMED_OUT,
        message="Reading the agent took too long and stopped. Build again.",
        retryable=True,
        started_before=cutoff,
    )
    if failed:
        logger.warning("design_reading_timed_out", environment_id=str(job.id))
    return failed


def sweep_stale_readings() -> dict[str, int]:
    from simulate.models import SandboxSlot
    from simulate.services.sandbox_admission import has_fresh_waiting_slot
    from simulate.tasks.harness_agent_versions import schedule_design_reading

    job_ids = list(
        HostedHarnessJob.no_workspace_objects.filter(
            state=HostedHarnessJob.State.RECEIVED,
            payload__metadata__design_review__status=READING,
        ).values_list("id", flat=True)
    )
    counts = {"checked": 0, "failed": 0}
    for job_id in job_ids:
        counts["checked"] += 1
        redispatch = False
        try:
            with transaction.atomic():
                job = (
                    HostedHarnessJob.no_workspace_objects.select_for_update()
                    .filter(id=job_id)
                    .first()
                )
                if job is not None:
                    if fail_stale_reading(job):
                        counts["failed"] += 1
                    elif has_fresh_waiting_slot(
                        SandboxSlot.Kind.AGENT_READING,
                        owner_id_prefix=f"design:{job.id}:",
                    ):
                        redispatch = True
            if redispatch:
                schedule_design_reading(str(job_id))
                counts["redispatched"] = counts.get("redispatched", 0) + 1
        except Exception:
            logger.exception("design_reading_sweep_failed", environment_id=str(job_id))
    return counts


def reopen_reading(job: HostedHarnessJob) -> None:
    review = stored_review(job) or {}
    _write(
        job,
        {
            "status": READING,
            "agent_version_id": review.get("agent_version_id"),
            "created_at": timezone.now().isoformat(),
        },
    )
    job.state = HostedHarnessJob.State.RECEIVED
    job.current_stage = READING_STAGE
    job.failure = None
    job.terminal_at = None
    job.save(
        update_fields=[
            "payload",
            "state",
            "current_stage",
            "failure",
            "terminal_at",
            "updated_at",
        ]
    )
    _clear_auto_created_version_reading_failure(job, review)


def _pin_read_commit(job: HostedHarnessJob, commit_sha: str) -> None:
    source = (job.payload or {}).get("source") or {}
    if not commit_sha or source.get("kind") != "github" or source.get("commit_sha"):
        return
    job.payload = {**job.payload, "source": {**source, "commit_sha": commit_sha}}


def open_review_after_reading(
    job_id: str,
    *,
    code: str = "",
    message: str = "",
    retryable: bool = False,
    commit_sha: str = "",
) -> str:
    from simulate.services.agent_contracts import stored_read_contract
    from simulate.services.harness_agent_versions import _side_row

    with transaction.atomic():
        waiting = _waiting_on_reading(job_id)
        if waiting is None:
            return "closed"
        job, review = waiting
        runtime = _side_row(review.get("agent_version_id"), job=job)
        if runtime is None and not _named_version_in_scope(job, review):
            # Reading again names the same version, so this is not offered again.
            _close_reading(
                job,
                review,
                code=AGENT_VERSION_UNAVAILABLE,
                message="This agent version isn't available to this environment.",
                retryable=False,
            )
            return "failed"
        contract = (
            stored_read_contract(runtime.agent_version_id)
            if runtime is not None
            else None
        )
        if runtime is None or contract is None:
            _close_reading(
                job,
                review,
                code=code or "agent_design_missing",
                message=message
                or "Reading the agent left no design to review. Build again.",
                retryable=retryable or not code,
            )
            return "failed"
        _pin_read_commit(job, commit_sha)
        create_design_review(job, runtime, contract)
    logger.info("design_review_opened", environment_id=job_id)
    return "opened"


def _spread(total: int, count: int) -> list[int]:
    if count <= 0:
        return []
    base, extra = divmod(max(total, 0), count)
    return [base + (1 if index < extra else 0) for index in range(count)]


def _effective(proposal: dict[str, Any], edits: list[dict[str, Any]]) -> dict[str, Any]:
    view = copy.deepcopy(proposal)
    for kind in ("tables", "tools", "use_cases"):
        for item in view.get(kind) or []:
            item["removed"] = False
    for rule in view.get("rules") or []:
        rule.update(removed=False, edited=False, original_text=None)
    by_id = {
        (kind, item["id"]): item
        for kind, key in COLLECTIONS.items()
        for item in view.get(key) or []
    }
    for edit in edits:
        if edit["op"] == "add" and edit["kind"] == "rule":
            rule_id = str(edit.get("id") or "")
            if rule_id and ("rule", rule_id) not in by_id:
                added_rule = {
                    "id": rule_id,
                    "text": edit["text"],
                    "source": "your_change",
                    "removed": False,
                    "edited": True,
                    "original_text": None,
                }
                view.setdefault("rules", []).append(added_rule)
                by_id[("rule", rule_id)] = added_rule
            continue
        item = by_id.get((edit["kind"], edit.get("id")))
        if item is None:
            continue
        if edit["op"] == "remove":
            item["removed"] = True
        elif edit["op"] == "edit" and edit["kind"] == "rule":
            if item.get("original_text") is None:
                item["original_text"] = item["text"]
            item["text"] = edit["text"]
            item["edited"] = True
            item["source"] = "your_change"
    kept = [case for case in view.get("use_cases") or [] if not case["removed"]]
    counts = iter(_spread(view.get("scenario_count") or 0, len(kept)))
    for case in view.get("use_cases") or []:
        case["planned_scenarios"] = 0 if case["removed"] else next(counts)
    return view


def _named_version_in_scope(job: HostedHarnessJob, review: dict[str, Any]) -> bool:
    """Whether the agent version the design names, if any, is one of the job's
    organization and workspace."""
    version_id = review.get("agent_version_id")
    if not version_id:
        return True
    from simulate.services.harness_versioning.read import version_in_scope

    return version_in_scope(job, version_id)


def agent_changed(job: HostedHarnessJob, review: dict[str, Any]) -> bool:
    """Whether the agent version's stored contract was read again since this design
    was read. A build seeded from the reading replaces the contract under a new key
    but keeps the reading's record, so only a different record is a changed agent.
    Only a version of the job's organization and workspace is looked at."""
    version_id = review.get("agent_version_id")
    if not version_id or not review.get("source_contract_key"):
        return False
    if not _named_version_in_scope(job, review):
        return False
    from simulate.services.agent_contracts import (
        reading_digest,
        stored_read_contract,
        version_contract_key,
    )

    if version_contract_key(version_id) == review.get("source_contract_key"):
        return False
    if not review.get("source_reading"):
        return True
    current = stored_read_contract(version_id)
    return current is not None and reading_digest(current) != review["source_reading"]


def review_revision(review: dict[str, Any]) -> str:
    body = json.dumps(
        {
            "status": review.get("status") or AWAITING_APPROVAL,
            "proposal": review.get("proposal") or {},
            "edits": _with_ids(review.get("edits") or []),
            "contract": _reviewed_key(review),
        },
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _legacy_edit_id(edit: dict[str, Any]) -> str:
    return uuid.uuid5(
        uuid.NAMESPACE_OID, json.dumps(edit, sort_keys=True, default=str)
    ).hex


def _with_ids(edits: list[dict[str, Any]]) -> list[dict[str, Any]]:
    return [
        edit if edit.get("edit_id") else {**edit, "edit_id": _legacy_edit_id(edit)}
        for edit in edits
    ]


def extract_runtime_untestable_rules(
    job: HostedHarnessJob,
    rules: list[dict[str, Any]] | None = None,
) -> list[dict[str, Any]]:
    """Collect untestable_rules emitted in ALK's stage_outputs artifacts."""
    rule_list = rules or []
    rules_by_id = {str(rule["id"]): rule for rule in rule_list if rule.get("id")}
    rules_by_text = {
        str(rule["text"]).strip().casefold(): rule
        for rule in rule_list
        if str(rule.get("text") or "").strip()
    }
    found: list[dict[str, Any]] = []
    for output in getattr(job, "stage_outputs", None) or []:
        if not isinstance(output, dict):
            continue
        data = output.get("data")
        candidates = []
        if isinstance(data, dict) and isinstance(data.get("untestable_rules"), list):
            candidates.extend(data["untestable_rules"])
        elif isinstance(output.get("untestable_rules"), list):
            candidates.extend(output["untestable_rules"])
        for raw in candidates:
            entry = normalize_untestable_rule(raw, rules_by_id, rules_by_text)
            if entry is not None:
                found.append(entry)
    return found


def _merge_untestable_rules(
    view: dict[str, Any],
    runtime_entries: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    all_rules = view.get("rules") or []
    kept_rules = [rule for rule in all_rules if not rule.get("removed")]
    removed_tools = {
        tool["id"] for tool in view.get("tools") or [] if tool.get("removed")
    }
    removed_tables = {
        table["id"] for table in view.get("tables") or [] if table.get("removed")
    }
    rules_by_id = {str(rule["id"]): rule for rule in all_rules if rule.get("id")}
    rules_by_text = {
        str(rule["text"]).strip().casefold(): rule
        for rule in all_rules
        if str(rule.get("text") or "").strip()
    }
    explicit_entries: list[dict[str, Any]] = []
    for entry in view.get("untestable_rules") or []:
        if not isinstance(entry, dict):
            continue
        kept_reasons = [
            part.strip()
            for part in str(entry.get("reason") or "").split(";")
            if part.strip()
            and not part.strip().startswith(
                ("References unsupported tool ", "References removed ")
            )
        ]
        if kept_reasons:
            explicit_entries.append({**entry, "reason": "; ".join(kept_reasons)})

    dynamic_entries = detect_untestable_rules(
        kept_rules,
        view.get("unsupported") or [],
        removed_tools=removed_tools,
        removed_tables=removed_tables,
    )
    return merge_untestable_rules(
        [*explicit_entries, *dynamic_entries, *runtime_entries],
        rules_by_id=rules_by_id,
        rules_by_text=rules_by_text,
        include_removed=True,
    )


def design_document(job: HostedHarnessJob) -> dict[str, Any]:
    review = review_for(job)
    edits = review.get("edits") or []
    view = _effective(review.get("proposal") or {}, edits)
    removed_tools = {tool["id"] for tool in view.get("tools") or [] if tool["removed"]}
    runtime_untestable = extract_runtime_untestable_rules(job, view.get("rules") or [])
    return {
        "environment_id": str(job.id),
        "status": review.get("status") or AWAITING_APPROVAL,
        "agent_version_id": review.get("agent_version_id"),
        "agent_changed": agent_changed(job, review),
        "scenario_count": view.get("scenario_count") or 0,
        "tables": view.get("tables") or [],
        "tools": view.get("tools") or [],
        "rules": view.get("rules") or [],
        "use_cases": view.get("use_cases") or [],
        "brief": {
            "description": "",
            "channel": "chat",
            **(view.get("brief") or {}),
            "agent": _agent_label(job, review.get("agent_version_id")),
        },
        "actors": view.get("actors") or [],
        "unsupported": [
            {**one, "removed": one["tool"] in removed_tools}
            for one in view.get("unsupported") or []
        ],
        "untestable_rules": _merge_untestable_rules(view, runtime_untestable),
        "edits": _with_ids(edits),
        "revision": review_revision(review),
        "created_at": review.get("created_at"),
        "approved_at": review.get("approved_at"),
    }


def _agent_label(
    job: HostedHarnessJob, agent_version_id: str | None
) -> dict[str, str] | None:
    if not agent_version_id:
        return None
    from simulate.models import AgentVersion
    from simulate.services.harness_versioning.read import in_workspace

    version = (
        AgentVersion.no_workspace_objects.select_related("agent_definition")
        .filter(
            in_workspace(job),
            id=agent_version_id,
            organization_id=job.organization_id,
        )
        .first()
    )
    if version is None:
        return None
    return {
        "name": version.agent_definition.agent_name,
        "version": version.version_name or f"v{version.version_number}",
    }


def review_for(job: HostedHarnessJob) -> dict[str, Any]:
    review = stored_review(job)
    if review is None or (review.get("status") or AWAITING_APPROVAL) not in STATUSES:
        raise HostedHarnessError(
            "design_review_not_found",
            "This environment has no design waiting for review",
            status_code=404,
        )
    return review


def _locked(job: HostedHarnessJob) -> tuple[HostedHarnessJob, dict[str, Any]]:
    locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(id=job.id)
    return locked, review_for(locked)


def _require_open(review: dict[str, Any]) -> None:
    status = review.get("status") or AWAITING_APPROVAL
    if status != AWAITING_APPROVAL:
        raise HostedHarnessError(
            "design_review_closed",
            f"This design was already {status.replace('_', ' ')}",
            status_code=409,
        )


def _validate(view: dict[str, Any], edit: dict[str, Any]) -> None:
    op, kind = edit["op"], edit["kind"]
    if op == "add":
        if kind != "rule":
            raise HostedHarnessError(
                "design_edit_invalid",
                "Only rules can be added; other changes go through the builder",
                status_code=422,
            )
        rule_text = str(edit.get("text") or "").strip()
        if not rule_text:
            raise HostedHarnessError(
                "design_edit_invalid",
                "The rule needs some text",
                status_code=422,
            )
        if len(rule_text) > MAX_RULE_CHARS:
            raise HostedHarnessError(
                "design_edit_invalid",
                f"A rule can be at most {MAX_RULE_CHARS} characters",
                status_code=422,
            )
        return
    if op == "edit" and kind != "rule":
        raise HostedHarnessError(
            "design_edit_invalid",
            "Only rules can be reworded; other changes go through the builder",
            status_code=422,
        )
    item = next(
        (
            one
            for one in view.get(COLLECTIONS[kind]) or []
            if one["id"] == edit.get("id")
        ),
        None,
    )
    if item is None:
        raise HostedHarnessError(
            "design_item_not_found",
            f"No {kind.replace('_', ' ')} {edit.get('id')!r} in this design",
            status_code=404,
        )
    if item.get("removed"):
        raise HostedHarnessError(
            "design_edit_invalid",
            f"{edit.get('id')!r} is already removed",
            status_code=422,
        )
    if op == "remove" and kind == "use_case":
        kept = [case for case in view.get("use_cases") or [] if not case["removed"]]
        require_use_case_kept(len(kept) - 1)


def _same_rewording(one: dict[str, Any], other: dict[str, Any]) -> bool:
    return (
        one["op"] == other["op"] == "edit"
        and one["kind"] == other["kind"]
        and one.get("id") == other.get("id")
    )


def add_edit(
    job: HostedHarnessJob,
    *,
    op: str,
    kind: str,
    item_id: str,
    text: str | None,
    user: User,
) -> HostedHarnessJob:
    """Record one change to the design; a rule reworded again replaces its earlier
    wording, so the list never holds more changes than the design has items."""
    with transaction.atomic():
        locked, review = _locked(job)
        _require_open(review)
        resolved_id = (
            f"rule-added-{uuid.uuid4().hex[:12]}"
            if op == "add"
            else str(item_id).strip()
        )
        record: dict[str, Any] = {"op": op, "kind": kind, "id": resolved_id}
        if op in ("edit", "add"):
            record["text"] = str(text or "").strip()
        edits = [
            one
            for one in _with_ids(review.get("edits") or [])
            if not _same_rewording(one, record)
        ]
        _validate(_effective(review.get("proposal") or {}, edits), record)
        record.update(
            edit_id=uuid.uuid4().hex,
            by=str(user.pk or ""),
            at=timezone.now().isoformat(),
        )
        _write(locked, {**review, "edits": [*edits, record]})
        locked.save(update_fields=["payload", "updated_at"])
    return locked


def undo_edit(job: HostedHarnessJob, edit_id: str, *, user: User) -> HostedHarnessJob:
    with transaction.atomic():
        locked, review = _locked(job)
        _require_open(review)
        edits = _with_ids(review.get("edits") or [])
        index = next(
            (at for at, edit in enumerate(edits) if edit["edit_id"] == edit_id), None
        )
        if index is None:
            raise HostedHarnessError(
                "design_edit_gone",
                "This change was already undone or replaced",
                status_code=409,
            )
        undone = edits.pop(index)
        _write(locked, {**review, "edits": edits})
        locked.save(update_fields=["payload", "updated_at"])
    logger.info(
        "design_review_edit_undone",
        environment_id=str(job.id),
        user_id=str(user.pk or ""),
        op=undone["op"],
        kind=undone["kind"],
    )
    return locked


def _mentions(text: str, name: str) -> bool:
    return (
        bool(name)
        and re.search(rf"\b{re.escape(name)}\b", text or "", re.I) is not None
    )


def _feeds_from(origin: str, name: str) -> bool:
    return origin == name or origin.startswith(f"{name}.")


def _tools_needing(tools: list[dict[str, Any]], item_id: str) -> dict[str, str]:
    affected: dict[str, str] = {}
    frontier = [item_id]
    while frontier:
        name = frontier.pop()
        for tool in tools:
            if tool["name"] == item_id or tool["name"] in affected:
                continue
            if name in tool["requires"]:
                affected[tool["name"]] = f"needs {name} to run first"
            elif any(
                _feeds_from(origin, name) for origin in tool["inputs_from"].values()
            ):
                affected[tool["name"]] = f"takes its input from {name}"
            else:
                continue
            frontier.append(tool["name"])
    return affected


def _tools_using(tools: list[dict[str, Any]], table: str) -> dict[str, str]:
    affected: dict[str, str] = {}
    for tool in tools:
        text = " ".join((tool["description"], tool["effects"], tool["refuses"]))
        if table in (tool.get("tables_changed") or []):
            affected[tool["name"]] = f"changes {table}"
        elif table in (tool.get("tables_read") or []):
            affected[tool["name"]] = f"reads {table}"
        elif _mentions(text, table):
            affected[tool["name"]] = f"reads or changes {table}"
    return affected


def _mentions_any(text: str, names: list[str]) -> bool:
    return any(
        _mentions(text, alias)
        for name in names
        for alias in (name, name.replace("_", " "))
    )


def impact(job: HostedHarnessJob, kind: str, item_id: str) -> dict[str, Any]:
    review = review_for(job)
    view = _effective(review.get("proposal") or {}, review.get("edits") or [])
    tools = [tool for tool in view.get("tools") or [] if not tool["removed"]]
    rules = [rule for rule in view.get("rules") or [] if not rule["removed"]]
    use_cases = [case for case in view.get("use_cases") or [] if not case["removed"]]
    if kind == "tool":
        affected = _tools_needing(tools, item_id)
    elif kind == "table":
        affected = _tools_using(tools, item_id)
    else:
        affected = {}
    named = [item_id, *affected] if kind in ("tool", "table") else []
    return {
        "kind": kind,
        "id": item_id,
        "tools": [{"name": name, "reason": why} for name, why in affected.items()],
        "rules": [
            {"id": rule["id"], "text": rule["text"]}
            for rule in rules
            if _mentions_any(rule["text"], named)
        ],
        "use_cases": [
            {"id": case["id"], "text": case["text"]}
            for case in use_cases
            if _mentions_any(case["text"], named)
        ],
    }


def _approver(user: User) -> dict[str, str] | None:
    if not user.pk:
        return None
    name = getattr(user, "name", "") or getattr(user, "email", "")
    return {"id": str(user.pk), "name": str(name or "")}


def _agent_changed_refusal() -> HostedHarnessError:
    return HostedHarnessError(
        "design_agent_changed",
        "The agent changed after this design was read; discard it and build again",
        status_code=409,
    )


def _require_agent_current(job: HostedHarnessJob, review: dict[str, Any]) -> None:
    if not _named_version_in_scope(job, review):
        raise HostedHarnessError(
            AGENT_VERSION_UNAVAILABLE,
            "This design's agent version isn't available to this environment",
            status_code=409,
        )
    if agent_changed(job, review):
        raise _agent_changed_refusal()


def _require_open_at(review: dict[str, Any], revision: str) -> None:
    if review.get("status") == APPROVED and revision not in (
        review_revision(review),
        review_revision({**review, "status": AWAITING_APPROVAL}),
    ):
        raise HostedHarnessError(
            "design_review_changed",
            "Someone approved a different version of this design; that one is "
            "being built",
            status_code=409,
        )
    _require_open(review)


def _require_revision(review: dict[str, Any], revision: str) -> None:
    if review_revision(review) != revision:
        raise HostedHarnessError(
            "design_review_changed",
            "This design changed since you opened it; look it over again and approve",
            status_code=409,
        )


def _store_approved_contract(job: HostedHarnessJob, review: dict[str, Any]) -> str:
    from simulate.services.agent_contracts import (
        SEED_MAX_BYTES,
        contract_bytes,
        read_contract,
        store_environment_contract,
    )

    _require_agent_current(job, review)
    source = read_contract(_own_reviewed_key(job, review))
    if source is None:
        raise HostedHarnessError(
            "design_contract_unreadable",
            "The agent's design could not be read; try approving again",
            status_code=503,
        )
    edits = review.get("edits") or []
    edited = apply_edits_to_contract(source, edits) if edits else source
    if edits and len(contract_bytes(edited)) > SEED_MAX_BYTES:
        raise HostedHarnessError(
            "design_too_large",
            "This design is too large to build with your changes",
            status_code=422,
        )
    key = store_environment_contract(
        organization_id=job.organization_id, environment_id=job.id, contract=edited
    )
    if key is None:
        raise HostedHarnessError(
            "design_contract_not_stored",
            "Your changes could not be saved; try approving again",
            status_code=503,
        )
    return key


def has_review_sources(job: HostedHarnessJob) -> bool:
    metadata = (job.payload or {}).get("metadata") or {}
    return bool(
        metadata.get("build_source_selection")
        and metadata.get("source_review_id")
        and isinstance(metadata.get(REVIEW_KEY), dict)
    )


def _sources_left_to_accept(job: HostedHarnessJob, revision: str) -> bool:
    from simulate.services.harness_designs import AWAITING_REVIEW

    review = stored_review(job) or {}
    return (
        has_review_sources(job)
        and review.get("status") == APPROVED
        and job.state == HostedHarnessJob.State.QUEUED
        and job.current_stage == AWAITING_REVIEW
        and revision
        in (
            review_revision(review),
            review_revision({**review, "status": AWAITING_APPROVAL}),
        )
    )


def _sources_refusal(sourced: bool, sources: dict[str, Any] | None) -> None:
    if sourced and sources is None:
        raise HostedHarnessError(
            "design_sources_unreviewed",
            "Review the sources on this page, then approve them with the design",
            status_code=409,
        )
    if not sourced and sources is not None:
        raise HostedHarnessError(
            "design_sources_not_found",
            "This design has no sources to approve",
            status_code=422,
        )


def _require_own_sources(job: HostedHarnessJob, sources: dict[str, Any] | None) -> None:
    expected = ((job.payload or {}).get("metadata") or {}).get("source_review_id")
    if sources is not None and expected and str(sources["review_id"]) != str(expected):
        raise HostedHarnessError(
            "design_sources_mismatch",
            "These sources belong to a different build",
            status_code=409,
        )


def _accept_sources(request: Any, sources: dict[str, Any]) -> None:
    from simulate.services.harness_source_reviews import accept_review

    accept_review(
        request,
        sources["review_id"],
        expected_revision=sources["expected_revision"],
        expected_draft_digest=sources["expected_draft_digest"],
        expected_schema_digest=sources["expected_schema_digest"],
        decisions=sources["decisions"],
        idempotency_key=sources["idempotency_key"],
    )


def _retry_source_accept(
    job: HostedHarnessJob,
    revision: str,
    sources: dict[str, Any] | None,
    request: Any,
) -> HostedHarnessJob | None:
    if sources is None:
        return None
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        if not _sources_left_to_accept(locked, revision):
            return None
        _accept_sources(request, sources)
    logger.info("design_review_sources_accept_retried", environment_id=str(job.id))
    return locked


def _back_to_waiting(job: HostedHarnessJob, review: dict[str, Any]) -> None:
    _write(
        job,
        {
            **review,
            "status": AWAITING_APPROVAL,
            "approved_by": None,
            "approved_at": None,
            "approved_contract_key": "",
            "approved_seed_key": "",
        },
    )
    job.state = HostedHarnessJob.State.RECEIVED
    job.current_stage = AWAITING_STAGE
    job.save(update_fields=["payload", "state", "current_stage", "updated_at"])


def reopen_after_sources_refused(job_id: Any, review_id: Any) -> bool:
    from functools import partial

    from simulate.services.agent_contracts import remove_contract
    from simulate.services.harness_designs import AWAITING_REVIEW

    with transaction.atomic():
        job = (
            HostedHarnessJob.no_workspace_objects.select_for_update()
            .filter(id=job_id)
            .first()
        )
        review = stored_review(job) if job is not None else None
        if (
            job is None
            or review is None
            or review.get("status") != APPROVED
            or job.state != HostedHarnessJob.State.QUEUED
            or job.current_stage != AWAITING_REVIEW
            or ((job.payload or {}).get("metadata") or {}).get("source_review_id")
            != str(review_id)
        ):
            return False
        seed_key = _environment_key(
            job, review.get("approved_seed_key") or review.get("approved_contract_key")
        )
        _back_to_waiting(job, review)
        if seed_key:
            transaction.on_commit(partial(remove_contract, seed_key))
    logger.info("design_review_reopened_sources_refused", environment_id=str(job_id))
    return True


def approve(
    job: HostedHarnessJob,
    *,
    user: User,
    base_url: str,
    revision: str,
    sources: dict[str, Any] | None = None,
    request: Any = None,
) -> HostedHarnessJob:
    """Start the build from the design as changed. The design, changed or not, is
    stored on the environment first, so the build seeds from exactly what was
    approved even after another build replaces the version's contract. Refused
    with 409 when the design is closed, the job is not waiting, the agent changed or is
    not one of the environment's organization and workspace, or the design is no
    longer the ``revision`` the person approved, and with 503 when the
    build could not be started. A design read with picked sources accepts them in the
    same transaction; the source review's worker starts the build once they are applied."""
    from simulate.services.agent_contracts import remove_contract
    from simulate.services.harness_agent_versions import _side_row, browser_gate
    from simulate.services.harness_designs import AWAITING_REVIEW
    from simulate.services.harness_usage import require_harness_authoring
    from simulate.temporal.client import start_hosted_harness_gateway_workflow

    require_harness_authoring(str(job.organization_id))
    _require_own_sources(job, sources)
    retried = _retry_source_accept(job, revision, sources, request)
    if retried is not None:
        return retried
    first = review_for(job)
    _require_open_at(first, revision)
    _require_revision(first, revision)
    _sources_refusal(has_review_sources(job), sources)
    # The reading may have found a browser agent; refused before the build starts
    # unless this job configures a browser or desktop sandbox runtime.
    browser_gate(
        _side_row(job.agent_version_id) if job.agent_version_id else None,
        payload=job.payload,
    )
    edits = first.get("edits") or []
    seed_key = (
        _store_approved_contract(job, first) if _reviewed_key(first) or edits else ""
    )
    contract_key = seed_key if edits else ""
    try:
        with transaction.atomic():
            locked, review = _locked(job)
            _require_open_at(review, revision)
            if locked.state != HostedHarnessJob.State.RECEIVED:
                raise HostedHarnessError(
                    "design_review_not_waiting",
                    "This environment is not waiting for approval",
                    status_code=409,
                )
            _require_revision(review, revision)
            _require_agent_current(locked, review)
            sourced = has_review_sources(locked)
            _sources_refusal(sourced, sources)
            _write(
                locked,
                {
                    **review,
                    "status": APPROVED,
                    "approved_by": _approver(user),
                    "approved_at": timezone.now().isoformat(),
                    "approved_contract_key": contract_key,
                    "approved_seed_key": seed_key,
                },
            )
            # The approval starts a new build under this job's id: what an earlier
            # attempt's lapsed lease left must not carry its place into it.
            from simulate.services.sandbox_admission import (
                fence_lapsed_hosted_job_slots,
            )

            fence_lapsed_hosted_job_slots(locked.id)
            locked.state = HostedHarnessJob.State.QUEUED
            locked.current_stage = AWAITING_REVIEW if sourced else "queued"
            locked.save(
                update_fields=["payload", "state", "current_stage", "updated_at"]
            )
            if sourced and sources is not None:
                _accept_sources(request, sources)
    except Exception:
        if seed_key:
            remove_contract(seed_key)
        raise
    if sourced:
        logger.info(
            "design_review_approved_with_sources",
            environment_id=str(locked.id),
            user_id=str(user.pk or ""),
            edits=len(edits),
        )
        return locked
    retry = locked.payload["retry"]
    try:
        start_hosted_harness_gateway_workflow(
            str(locked.id),
            base_url,
            retry["max_infrastructure_attempts"],
            retry["initial_backoff_seconds"],
            retry["max_backoff_seconds"],
        )
    except Exception as exc:
        with transaction.atomic():
            reverted = HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=locked.id
            )
            current = stored_review(reverted) or {}
            still_queued = (
                reverted.state == HostedHarnessJob.State.QUEUED
                and current.get("status") == APPROVED
            )
            if still_queued:
                _back_to_waiting(reverted, current)
        if seed_key and still_queued:
            remove_contract(seed_key)
        logger.warning(
            "design_review_build_not_started",
            environment_id=str(locked.id),
            exc_info=True,
        )
        raise HostedHarnessError(
            "scheduler_unavailable",
            "The build could not start; the design is still waiting for approval",
            status_code=503,
        ) from exc
    logger.info(
        "design_review_approved",
        environment_id=str(locked.id),
        user_id=str(user.pk or ""),
        edits=len(edits),
    )
    return locked


def discard(job: HostedHarnessJob, *, user: User) -> HostedHarnessJob:
    """Drop the design and the environment with it, through the one delete path."""
    from simulate.services.hosted_harness import delete_environment

    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=job.id
        )
        review = stored_review(locked)
        if review is None or review.get("status") != READING:
            _require_open(review_for(locked))
        delete_environment(locked, reason=DISCARD_REASON)
    logger.info(
        "design_review_discarded",
        environment_id=str(job.id),
        user_id=str(user.pk or ""),
    )
    return HostedHarnessJob.all_objects.get(id=job.id)

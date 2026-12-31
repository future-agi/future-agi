"""The steps a new code version of an Agents-page agent goes through, one per
activity of AgentVersionWorkflow: a newer version supersedes it, its code is
stored, it is read, then checked and activated as any version is. Each step
records what it did on the version's side row and can run again."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

import structlog
from django.conf import settings
from django.db import transaction
from django.utils import timezone

from simulate.models import AgentVersion, HarnessAgentVersionRuntime
from simulate.models.agent_setup import AgentVersionSetup
from simulate.services.agent_contracts import (
    store_version_contract,
    stored_read_contract,
)
from simulate.services.agent_reading import MODEL_ERROR, gateway_failure_kind
from simulate.services.agent_reading_sandbox import ReadOutcome, read_version
from simulate.services.agent_setup import AgentStoreError, store_agent, stored_agent
from simulate.services.connected_agent_config import CONNECTION_ERRORS
from simulate.services.harness_agent_versions import (
    CONNECTED_OWNER,
    SIMULATION_RUNNER_UNAVAILABLE_CODE,
    SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
    _side_row,
    credential_file_names,
    preflight_agent_version,
)
from simulate.services.hosted_harness import HostedHarnessError
from simulate.utils.websocket_notifications import schedule_agent_runtime_update

logger = structlog.get_logger(__name__)

Status = HarnessAgentVersionRuntime.PreflightStatus
SourceKind = HarnessAgentVersionRuntime.SourceKind
Trigger = HarnessAgentVersionRuntime.Trigger
CODE_KINDS = (SourceKind.GITHUB, SourceKind.ARCHIVE)

STEP_SNAPSHOT = "snapshot"
STEP_READING = "reading"
STEP_CHECK = "check"
STEP_DONE = "done"
# A reading that cannot be had after its retries; the version can be retried by hand.
UNAVAILABLE = "agent_reading_unavailable"
SUPERSEDED = "superseded"
NO_PRIOR_READING = "no_prior_reading"


@dataclass(frozen=True)
class StepOutcome:
    status: str
    code: str = ""
    message: str = ""
    retryable: bool = False


def reading_enabled() -> bool:
    return bool(getattr(settings, "HARNESS_AGENT_READING_ENABLED", False))


def workflow_applies(runtime: HarnessAgentVersionRuntime | None) -> bool:
    """Whether a version goes through the workflow: a code version of an Agents-page
    agent while readings are on, unless a credentials-only change has no parent
    reading to reuse. Every other version keeps the plain check."""
    return (
        reading_enabled()
        and runtime is not None
        and runtime.source_kind in CODE_KINDS
        and (runtime.agent_payload or {}).get("definition_owner") == CONNECTED_OWNER
        and not _skips_unread_credentials_reading(runtime)
    )


def workflow_applies_to(version_id: Any) -> bool:
    return workflow_applies(_side_row(version_id))


def document_reading_applies(runtime: HarnessAgentVersionRuntime | None) -> bool:
    """Whether a version is read only for its document: a later code version of an
    agent made with its environment, while readings are on, unless a credentials-only
    change has no parent reading to reuse. Its first version takes the document its
    environment's build writes."""
    return (
        reading_enabled()
        and runtime is not None
        and runtime.parent_id is not None
        and runtime.source_kind in CODE_KINDS
        and (runtime.agent_payload or {}).get("definition_owner") != CONNECTED_OWNER
        and not _skips_unread_credentials_reading(runtime)
    )


def document_reading_applies_to(version_id: Any) -> bool:
    return document_reading_applies(_side_row(version_id))


def _note(version_id: Any, **changes: Any) -> None:
    """Merge ``changes`` into the version's preflight report, under its lock."""
    with transaction.atomic():
        runtime = _side_row(version_id, lock=True)
        if runtime is None:
            return
        report = {**(runtime.preflight_report or {}), **changes}
        updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            id=runtime.id
        ).update(preflight_report=report, updated_at=timezone.now())
        if updated:
            schedule_agent_runtime_update(runtime, stage=changes.get("step"))


def supersede(version_id: Any) -> list[str]:
    """Set aside the agent's older versions still before their check: a burst of
    pushes reads only the newest. Returns the ids of the versions set aside."""
    runtime = _side_row(version_id)
    if runtime is None or not workflow_applies(runtime):
        return []
    older = list(
        HarnessAgentVersionRuntime.no_workspace_objects.filter(
            agent_definition_id=runtime.agent_definition_id,
            preflight_status=Status.PENDING,
            source_kind__in=CODE_KINDS,
            agent_payload__definition_owner=CONNECTED_OWNER,
            agent_version__version_number__lt=runtime.agent_version.version_number,
        )
        .exclude(id=runtime.id)
        .values_list("agent_version_id", flat=True)
    )
    superseded = []
    for older_id in older:
        with transaction.atomic():
            locked = _side_row(older_id, lock=True)
            if locked is None or locked.preflight_status != Status.PENDING:
                continue
            payload = locked.agent_payload or {}
            # A version an environment asked for is its own to wait for.
            if payload.get("requested_by_environments") or payload.get(
                "created_for_environment"
            ):
                continue
            report = {
                **(locked.preflight_report or {}),
                "step": STEP_DONE,
                "reading": {
                    "status": "superseded",
                    "code": SUPERSEDED,
                    "message": "Superseded by a newer version",
                    "retryable": False,
                    "by_version_id": str(version_id),
                },
            }
            updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
                id=locked.id
            ).update(
                preflight_status=Status.DISCARDED,
                preflight_report=report,
                updated_at=timezone.now(),
            )
            if updated:
                schedule_agent_runtime_update(locked, state=Status.DISCARDED)
            from simulate.services.harness_held_builds import release_on_commit

            release_on_commit(older_id)
        superseded.append(str(older_id))
        logger.info(
            "agent_version_superseded",
            version_id=str(older_id),
            by_version_id=str(version_id),
        )
    return superseded


def snapshot(version_id: Any) -> StepOutcome:
    """Make sure the version's code is stored: a commit not yet archived is fetched
    once and kept, so every later read is from the archive."""
    from simulate.services.agent_reading_sandbox import version_source
    from simulate.services.harness_versioning.archives import archive_exists
    from simulate.services.hosted_harness_gateway import (
        _source_object_key,
        acquire_source_archive,
    )

    runtime = _side_row(version_id)
    if runtime is None or runtime.preflight_status != Status.PENDING:
        return StepOutcome("skipped", code="not_pending")
    _note(version_id, step=STEP_SNAPSHOT)
    source = version_source(runtime)
    try:
        if runtime.source_kind == SourceKind.ARCHIVE:
            key = _source_object_key(
                runtime.organization_id, str(source.get("archive_artifact_id") or "")
            )
            if not archive_exists(key):
                return StepOutcome(
                    "failed",
                    code="archive_source_not_found",
                    message="The upload expired; upload the folder again",
                )
            _warm_compare(runtime)
            return StepOutcome("done")
        _body, commit = acquire_source_archive(
            runtime.organization_id,
            runtime.workspace_id,
            source,
            label=str(version_id),
            require_stored=True,
        )
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        return StepOutcome("failed", code=exc.code, message=exc.message)
    if commit and commit != str(source.get("commit_sha") or "").lower():
        with transaction.atomic():
            locked = _side_row(version_id, lock=True)
            if locked is not None and not (locked.source or {}).get("commit_sha"):
                locked.source = {**(locked.source or {}), "commit_sha": commit}
                locked.save(update_fields=["source", "updated_at"])
    _warm_compare(runtime)
    return StepOutcome("done")


def _warm_compare(runtime: HarnessAgentVersionRuntime) -> None:
    from simulate.services.agent_code_compare import warm_compare

    warm_compare(runtime.agent_version)


def _same_code(
    runtime: HarnessAgentVersionRuntime, parent: HarnessAgentVersionRuntime
) -> bool:
    if (
        runtime.source_kind != parent.source_kind
        or runtime.source_kind not in CODE_KINDS
    ):
        return False
    mine, theirs = runtime.source or {}, parent.source or {}
    if runtime.source_kind == SourceKind.ARCHIVE:
        return bool(mine.get("archive_artifact_id")) and mine.get(
            "archive_artifact_id"
        ) == theirs.get("archive_artifact_id")
    return (
        bool(mine.get("commit_sha"))
        and str(mine.get("commit_sha")).lower()
        == str(theirs.get("commit_sha") or "").lower()
        and (mine.get("subfolder") or "") == (theirs.get("subfolder") or "")
    )


def _same_source(
    runtime: HarnessAgentVersionRuntime, parent: HarnessAgentVersionRuntime
) -> bool:
    if _same_code(runtime, parent):
        return True
    if (
        runtime.source_kind != SourceKind.GITHUB
        or parent.source_kind != SourceKind.GITHUB
    ):
        return False
    mine, theirs = runtime.source or {}, parent.source or {}
    if mine.get("commit_sha") or theirs.get("commit_sha"):
        return False
    return (
        bool(mine.get("repository"))
        and mine.get("repository") == theirs.get("repository")
        and (mine.get("ref") or "") == (theirs.get("ref") or "")
        and (mine.get("subfolder") or "") == (theirs.get("subfolder") or "")
    )


def _reuse_parent_reading(
    runtime: HarnessAgentVersionRuntime, parent: HarnessAgentVersionRuntime
) -> bool:
    """A version on the same code as its parent takes the parent's document and
    contract; no reading runs. A code version reuses its parent's reading only
    when the parent also has a stored contract."""
    document = stored_agent(
        parent.agent_version_id, with_raw_setup=True, include_stale=True
    )
    if document is None:
        return False
    contract = stored_read_contract(parent.agent_version_id)
    if runtime.source_kind in CODE_KINDS and contract is None:
        return False
    setup = AgentVersionSetup.no_workspace_objects.filter(
        agent_version_id=parent.agent_version_id
    ).first()
    try:
        store_agent(
            agent_version_id=runtime.agent_version_id,
            agent=document,
            sdk_version=setup.sdk_version if setup else "",
            origin=setup.origin if setup else AgentVersionSetup.Origin.READING,
        )
    except AgentStoreError as exc:
        logger.warning(
            "agent_reading_not_reused",
            version_id=str(runtime.agent_version_id),
            parent_version_id=str(parent.agent_version_id),
            code=exc.code,
        )
        return False
    if contract:
        stored = store_version_contract(
            organization_id=runtime.organization_id,
            agent_version_id=runtime.agent_version_id,
            contract=contract,
        )
        if runtime.source_kind in CODE_KINDS and not stored:
            return False
    return True


def _has_stored_document(version_id: Any, *, require_contract: bool = False) -> bool:
    qs = AgentVersionSetup.no_workspace_objects.filter(
        agent_version_id=version_id, status=AgentVersionSetup.Status.STORED
    )
    if require_contract:
        qs = qs.exclude(contract_object_key="")
    return qs.exists()


def _skips_unread_credentials_reading(
    runtime: HarnessAgentVersionRuntime | None,
) -> bool:
    """Whether a credentials-only change on the same code as a passing parent
    should skip reading because that parent has no stored reading to reuse."""
    if (
        runtime is None
        or getattr(runtime, "trigger", None) != Trigger.CREDENTIALS
        or not runtime.parent_id
        or runtime.source_kind not in CODE_KINDS
    ):
        return False
    parent = (
        HarnessAgentVersionRuntime.no_workspace_objects.defer("credential_blob")
        .filter(id=runtime.parent_id)
        .first()
    )
    if (
        parent is None
        or parent.preflight_status not in (Status.PASSED, Status.LEGACY)
        or not _same_source(runtime, parent)
    ):
        return False
    return not _has_stored_document(parent.agent_version_id)


def skips_unread_credentials_reading(version_id: Any) -> bool:
    return _skips_unread_credentials_reading(_side_row(version_id))


def reuse_parent_reading(version_id: Any) -> str | None:
    """Give a version without a document its parent's reading when both stand on
    the same code; the parent's version id when that happened, else None and the
    version is to be read."""
    runtime = _side_row(version_id)
    if runtime is None or not runtime.parent_id:
        return None
    if _has_stored_document(
        version_id, require_contract=runtime.source_kind in CODE_KINDS
    ):
        return None
    parent = (
        HarnessAgentVersionRuntime.no_workspace_objects.defer("credential_blob")
        .filter(id=runtime.parent_id)
        .first()
    )
    if (
        parent is None
        or not _same_code(runtime, parent)
        or not _reuse_parent_reading(runtime, parent)
    ):
        return None
    return str(parent.agent_version_id)


def read(version_id: Any, *, check_id: str | None = None) -> StepOutcome:
    """Read the version's agent, unless it already has a document, its parent's
    reading stands for the same code, or a credentials-only change has no parent
    reading to reuse. A failure the next attempt may outlive is raised; any other
    is returned. ``check_id`` names the check, the same on every retry of this
    step; the reading's charge is keyed by it."""
    runtime = _side_row(version_id)
    if runtime is None or runtime.preflight_status != Status.PENDING:
        return StepOutcome("skipped", code="not_pending")
    if _has_stored_document(
        version_id, require_contract=runtime.source_kind in CODE_KINDS
    ):
        _note(version_id, reading={"status": "stored"})
        return StepOutcome("skipped", code="already_read")
    if _skips_unread_credentials_reading(runtime):
        _note(version_id, reading={"status": "skipped", "code": NO_PRIOR_READING})
        return StepOutcome("skipped", code=NO_PRIOR_READING)
    _note(version_id, step=STEP_READING)
    reused_from = reuse_parent_reading(version_id)
    if reused_from is not None:
        _note(version_id, reading={"status": "reused", "from_version_id": reused_from})
        return StepOutcome("skipped", code="reused")
    outcome: ReadOutcome = read_version(version_id, check_id=check_id)
    if outcome.status == "stored":
        _note(version_id, reading={"status": "stored", "spend": outcome.spend})
        return StepOutcome("done")
    if outcome.status == "skipped":
        return StepOutcome("skipped", code=outcome.code)
    reading_note: dict[str, Any] = {
        "status": "failed",
        "code": outcome.code,
        "message": outcome.message,
        "retryable": outcome.retryable,
        "spend": outcome.spend,
    }
    if outcome.details:
        reading_note["details"] = dict(outcome.details)
    _note(version_id, reading=reading_note)
    return StepOutcome(
        "failed",
        code=outcome.code,
        message=outcome.message,
        retryable=outcome.retryable,
    )


def check(version_id: Any) -> str:
    """Today's check of the version's credentials, then its activation."""
    version = AgentVersion._base_manager.filter(id=version_id).first()
    if version is None:
        return "missing"
    _note(version_id, step=STEP_CHECK)
    status = preflight_agent_version(version).status
    _note(version_id, step=STEP_DONE)
    return str(status)


def fail(version_id: Any, *, code: str, message: str, retryable: bool) -> None:
    """End the version's check on a failure of its own steps; a retry starts it again."""
    with transaction.atomic():
        runtime = _side_row(version_id, lock=True)
        if runtime is None or runtime.preflight_status != Status.PENDING:
            return
        report = {
            **(runtime.preflight_report or {}),
            "step": STEP_DONE,
            "error": code,
            "reading": {
                **((runtime.preflight_report or {}).get("reading") or {}),
                "status": "failed",
                "code": code,
                "message": message[:2000],
                "retryable": retryable,
            },
        }
        now = timezone.now()
        updated = HarnessAgentVersionRuntime.no_workspace_objects.filter(
            id=runtime.id
        ).update(
            preflight_status=Status.FAILED,
            preflight_report=report,
            preflighted_at=now,
            updated_at=now,
        )
        if updated:
            schedule_agent_runtime_update(runtime, state=Status.FAILED)
        from simulate.services.harness_held_builds import release_on_commit

        release_on_commit(version_id)
    logger.info("agent_version_failed", version_id=str(version_id), code=code)


_PROVIDER_TARGET_REASON_MESSAGES: dict[str, str] = {
    "not_found": (
        "Couldn't find this agent on the provider. Check the agent ID, channel"
        " (Voice vs Chat), and API key."
    ),
    "auth_rejected": (
        "Provider rejected credentials while looking up this agent. Check your"
        " API key and permissions."
    ),
    "worker_not_joined": (
        "LiveKit agent didn't join the test room in time. Confirm your LiveKit"
        " worker is running and matches the agent name."
    ),
    "unreachable": (
        "Provider didn't answer when looking up this agent. Retry the check."
    ),
    "provider_error": (
        "Provider returned an error while checking this agent. Retry the check."
    ),
}

_SOURCE_REPORT_ERROR_MESSAGES: dict[str, str] = {
    "github_repository_invalid": (
        "Invalid GitHub repository format. Use owner/repository, for example"
        " acme/support-agent."
    ),
    "github_ref_invalid": ("Invalid GitHub ref. Use a branch, tag, or commit SHA."),
    "github_ref_not_found": (
        "GitHub ref was not found. Use a branch, tag, or commit SHA that exists"
        " in the repository."
    ),
    "github_repository_not_found": (
        "GitHub repository was not found, or it is private and the GitHub App"
        " is not installed on it. Check the owner/repository spelling and"
        " GitHub App access."
    ),
    "github_clone_failed": (
        "Couldn't clone the GitHub repository. Check that the repository exists"
        " and, for a private repository, that the GitHub App is installed on it."
    ),
    "github_installation_token_failed": (
        "Couldn't authenticate with GitHub for this repository. Reinstall the"
        " GitHub App on this repository."
    ),
    "github_installation_token_missing": (
        "GitHub App installation access is missing for this repository."
        " Reinstall the GitHub App on this repository."
    ),
    "github_commit_mismatch": (
        "The commit SHA does not exist on the selected ref. Use a commit SHA"
        " that exists on that ref."
    ),
    "archive_artifact_missing": (
        "The uploaded project archive is missing. Upload the project folder again."
    ),
    "archive_source_not_found": (
        "The uploaded project archive could not be found. Upload the project"
        " folder again."
    ),
    "source_archive_too_large": (
        "The uploaded project archive is too large. Remove dependencies, build"
        " output, and recordings from the upload."
    ),
    "archive_too_large": (
        "The uploaded project archive is too large. Remove dependencies, build"
        " output, and recordings from the upload."
    ),
    "archive_missing": (
        "The uploaded project archive is missing. Upload the project folder again."
    ),
    "archive_unreadable": (
        "The uploaded project archive could not be read. Upload a valid archive again."
    ),
}

_GITHUB_SOURCE_REPORT_ERROR_MESSAGES: dict[str, str] = {
    "source_archive_too_large": (
        "The GitHub repository exceeds the hosted source size limit."
        " Upload only the agent's folder as an archive."
    ),
}

_NON_RETRYABLE_REPORT_ERRORS: frozenset[str] = frozenset(
    {
        *CONNECTION_ERRORS,
        "github_repository_invalid",
        "github_ref_invalid",
        "github_ref_not_found",
        "github_repository_not_found",
        "github_installation_token_failed",
        "github_installation_token_missing",
        "github_commit_mismatch",
        "archive_artifact_missing",
        "archive_source_not_found",
        "source_archive_too_large",
        "archive_too_large",
        "archive_missing",
        "archive_unreadable",
        SIMULATION_RUNNER_UNAVAILABLE_CODE,
    }
)

_REPORT_ERROR_MESSAGES: dict[str, str] = {
    "preflight_error": "The agent check couldn't complete. Retry the check.",
    SIMULATION_RUNNER_UNAVAILABLE_CODE: SIMULATION_RUNNER_UNAVAILABLE_MESSAGE,
    **_SOURCE_REPORT_ERROR_MESSAGES,
    **CONNECTION_ERRORS,
}


def format_missing_credentials(
    missing: Iterable[str],
    credential_choices: Iterable[Mapping[str, Any]] = (),
) -> list[str]:
    """Human-readable missing credential clauses: strict names as-is, and each
    unsatisfied OR choice collapsed to ``one of A or B``."""
    missing_list = [str(name) for name in missing if name]
    missing_set = set(missing_list)
    unsatisfied = [
        choice
        for choice in credential_choices
        if isinstance(choice, Mapping)
        and not choice.get("satisfied")
        and choice.get("options")
        and any(
            str(alias) in missing_set
            for option in choice.get("options") or []
            for alias in option
        )
    ]
    if not unsatisfied:
        return missing_list
    choice_aliases = {
        str(alias)
        for choice in unsatisfied
        for option in choice.get("options") or []
        for alias in option
    }
    strict = [name for name in missing_list if name not in choice_aliases]
    choice_clauses = [
        "one of "
        + " or ".join(
            " + ".join(str(alias) for alias in option)
            for option in choice["options"]
            if option
        )
        for choice in unsatisfied
    ]
    return [*strict, *choice_clauses]


def preflight_failure_message(
    report: Mapping[str, Any] | None,
    *,
    failed_check: Mapping[str, Any] | None = None,
    source_kind: str = "",
) -> str:
    """Human-readable failure message for a failed preflight report, using only
    secret-safe fields (never echoing positive check labels like 'Provider agent reachable')."""
    data = report or {}
    error_code = str(data.get("error") or "")
    if error_code:
        if (
            source_kind == SourceKind.GITHUB
            and error_code in _GITHUB_SOURCE_REPORT_ERROR_MESSAGES
        ):
            return _GITHUB_SOURCE_REPORT_ERROR_MESSAGES[error_code]
        return _REPORT_ERROR_MESSAGES.get(
            error_code, "The agent check couldn't complete. Retry the check."
        )
    missing = sorted(str(name) for name in data.get("missing") or [] if name)
    if missing:
        formatted = format_missing_credentials(
            missing, data.get("credential_choices") or ()
        )
        return "Missing credentials: " + ", ".join(formatted)
    failed = failed_check
    if failed is None:
        failed = next(
            (
                check
                for check in data.get("checks") or []
                if isinstance(check, Mapping) and check.get("status") == "failed"
            ),
            None,
        )
    if failed is None:
        return "The agent check failed. Fix the configuration and retry."
    check_id = str(failed.get("id") or "")
    label = str(failed.get("label") or "").strip()
    check_missing = sorted(str(name) for name in failed.get("missing") or [] if name)
    invalid = sorted(str(name) for name in data.get("invalid") or [] if name)
    unverified = sorted(str(name) for name in data.get("unverified") or [] if name)
    reason_code = str(failed.get("reason_code") or "")

    if check_id == "credentials_valid":
        affected = unverified or invalid
        suffix = f" ({', '.join(affected)})" if affected else ""
        if reason_code == "unreachable":
            return (
                f"Couldn't reach the provider to verify credentials{suffix}."
                " Retry the check."
            )
        if reason_code == "provider_error":
            return (
                f"Provider returned an error while checking credentials{suffix}."
                " Retry the check."
            )
        if invalid:
            return (
                f"Provider rejected credentials ({', '.join(invalid)})."
                " Replace with a valid key and retry."
            )
        if unverified:
            return (
                f"Couldn't verify credentials with the provider ({', '.join(unverified)})."
                " Retry the check."
            )
        return "Provider didn't accept these credentials. Check your API key and retry."
    if check_id == "provider_target":
        if reason_code in _PROVIDER_TARGET_REASON_MESSAGES:
            return _PROVIDER_TARGET_REASON_MESSAGES[reason_code]
        return (
            "Couldn't reach this agent on the provider. Verify the agent ID,"
            " channel, and that the agent is running."
        )
    if check_id == "phone_routing":
        return (
            "Phone number didn't route to the agent. Check the number, SIP trunk,"
            " and dispatch rule."
        )
    if check_id == "platform_dialer":
        return "Platform outbound dialer is not configured on this deployment."
    if check_id == "source":
        return (
            "Couldn't reach the agent's source repository or archive. Check access"
            " and retry."
        )
    if check_id == "credentials_present":
        if check_missing:
            formatted = format_missing_credentials(
                check_missing, data.get("credential_choices") or ()
            )
            return "Missing required target credentials: " + ", ".join(formatted)
        return "Required target credentials are missing."
    if check_id == "credential_files":
        if check_missing:
            return "Missing required credential files: " + ", ".join(check_missing)
        return "Required credential file is missing."
    return f"{label} check failed." if label else "Agent check failed."


def _positive_int(value: Any) -> int | None:
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return None


def _call_limit_stage(spend: Any) -> tuple[int | None, int | None] | None:
    """The ``(calls, call_limit)`` of the stage that ran out of calls, else of the
    stage that made the most: each stage's limit is its own session's budget, so
    calls are never added up across stages."""
    stages = spend.get("stages") if isinstance(spend, Mapping) else None
    if not isinstance(stages, list):
        return None
    counted = [
        (_positive_int(stage.get("calls")), _positive_int(stage.get("call_limit")))
        for stage in stages
        if isinstance(stage, Mapping)
    ]
    counted = [one for one in counted if one[0] is not None]
    if not counted:
        return None
    exhausted = [
        one for one in counted if one[1] is not None and (one[0] or 0) >= one[1]
    ]
    return max(exhausted or counted, key=lambda one: one[0] or 0)


def reading_provider_failure(reading: Mapping[str, Any] | None) -> dict[str, str]:
    if not isinstance(reading, Mapping) or reading.get("code") != MODEL_ERROR:
        return {}
    raw_details = reading.get("details")
    details = raw_details if isinstance(raw_details, Mapping) else None
    status = details.get("status") if details is not None else None
    kind = gateway_failure_kind(status, details=details)
    return {"provider_failure": kind} if kind else {}


def reading_call_counts(reading: Mapping[str, Any] | None) -> dict[str, int]:
    """Safe positive integer ``calls`` / ``limit`` from a reading record's
    failure ``details`` or ``spend`` summary."""
    if not isinstance(reading, Mapping):
        return {}
    details = reading.get("details")
    calls = (
        _positive_int(details.get("calls")) if isinstance(details, Mapping) else None
    )
    limit = (
        _positive_int(details.get("limit")) if isinstance(details, Mapping) else None
    )
    if calls is None or limit is None:
        stage = _call_limit_stage(reading.get("spend"))
        if stage is not None:
            calls = calls if calls is not None else stage[0]
            limit = limit if limit is not None else stage[1]
    counts: dict[str, int] = {}
    if calls is not None:
        counts["calls"] = calls
    if limit is not None:
        counts["limit"] = limit
    return counts


def check_failure(runtime: HarnessAgentVersionRuntime | None) -> dict[str, Any] | None:
    """Why a version's check failed, for the page: its reading's failure when it
    has one, else the check's own error code and human-readable failure message."""
    if runtime is None or runtime.preflight_status not in (
        Status.FAILED,
        Status.DISCARDED,
    ):
        return None
    report = runtime.preflight_report or {}
    reading = report.get("reading") or {}
    if runtime.preflight_status == Status.DISCARDED:
        if reading.get("code") == SUPERSEDED:
            return {
                "code": SUPERSEDED,
                "message": str(reading.get("message") or ""),
                "retryable": False,
            }
        return None
    if reading.get("status") == "failed" and reading.get("code"):
        return {
            "code": str(reading["code"]),
            "message": str(reading.get("message") or ""),
            "retryable": bool(reading.get("retryable")),
            **reading_call_counts(reading),
            **reading_provider_failure(reading),
        }
    if report.get("error"):
        error_code = str(report["error"])
        return {
            "code": error_code,
            "message": preflight_failure_message(
                report, source_kind=str(runtime.source_kind or "")
            ),
            "retryable": error_code not in _NON_RETRYABLE_REPORT_ERRORS,
        }
    missing = sorted(str(name) for name in report.get("missing") or [])
    invalid = sorted(str(name) for name in report.get("rejected") or [])
    if missing:
        files = [name for name in missing if name in credential_file_names(report)]
        formatted = format_missing_credentials(
            missing, report.get("credential_choices") or ()
        )
        return {
            "code": "credentials_missing",
            "message": "Missing credentials: " + ", ".join(formatted),
            "retryable": False,
            "missing": missing,
            **({"invalid": invalid} if invalid else {}),
            **({"files": files} if files else {}),
        }
    if invalid:
        return {
            "code": "credentials_rejected",
            "message": "Rejected by the provider: " + ", ".join(invalid),
            "retryable": False,
            "invalid": invalid,
        }
    failed = next(
        (
            check
            for check in report.get("checks") or []
            if isinstance(check, dict) and check.get("status") == "failed"
        ),
        None,
    )
    if failed is not None:
        return {
            "code": f"{failed.get('id') or 'check'}_failed",
            "message": preflight_failure_message(report, failed_check=failed),
            "retryable": True,
        }
    return None


def check_step(runtime: HarnessAgentVersionRuntime | None) -> str | None:
    """Where a pending version's check stands, for the page."""
    if runtime is None or runtime.preflight_status != Status.PENDING:
        return None
    step = (runtime.preflight_report or {}).get("step")
    if step in (STEP_SNAPSHOT, STEP_READING, STEP_CHECK):
        return str(step)
    return STEP_READING if workflow_applies(runtime) else STEP_CHECK

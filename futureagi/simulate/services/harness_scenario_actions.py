"""Lifecycle actions on one environment's scenarios: validate, archive, restore, revisions.

The views stay thin: each action resolves its environment, then calls one function here. Errors are
``HostedHarnessError`` with a code and a status the views pass through.
"""

from __future__ import annotations

import re
from collections import Counter
from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any, Literal, NotRequired, Required, TypedDict

import structlog
from django.core.cache import cache
from django.core.exceptions import ValidationError as DjangoValidationError
from django.db import transaction
from django.utils import timezone

from simulate.constants.hosted_harness import VALIDATION_SETTLES
from simulate.models import (
    AgentVersion,
    HarnessEnvironmentVersion,
    HarnessSuiteMember,
    HarnessSuiteValidation,
    HarnessSuiteVersion,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.services.canonical_json import canonical_digest
from simulate.services.harness_scenario_sources import file_path
from simulate.services.hosted_harness import (
    PICK_OUT_OF_LINEAGE,
    HostedHarnessError,
    not_pickable,
    refuse_ungradable_suite_version,
)

logger = structlog.get_logger(__name__)

if TYPE_CHECKING:
    from simulate.services.harness_scenario_lifecycle import LifecycleView

REVISIONS_MAX = 50
NO_RESULTS = "Validation finished but recorded no results; try again."
VALIDATE_KEYS_MAX = 50
_KEY_SHAPE = re.compile(r"[A-Za-z0-9_.:-]+")


def _error(
    code: str, message: str, status_code: int, *, retryable: bool = False
) -> HostedHarnessError:
    return HostedHarnessError(
        code, message, status_code=status_code, retryable=retryable
    )


def _write(
    locked: HostedHarnessJob, suite: list[dict[str, Any]], **kwargs: Any
) -> None:
    """Write the suite draft; a change the archive cannot hold is a 409, never a server error."""
    from simulate.services.harness_versioning.drafts import write_suite_edit
    from simulate.services.hosted_harness_gateway import AuthoringArchiveKept

    try:
        write_suite_edit(locked, suite, **kwargs)
    except AuthoringArchiveKept as exc:
        raise _error(
            "scenario_files_missing",
            "This change would leave a scenario without its files, so it was not made. "
            "Ask the builder chat to make it instead.",
            409,
        ) from exc


def _environment_piece(
    piece: str, model: Any, environment: HostedHarnessJob, value: Any, default: Any
) -> Any:
    if value in (None, ""):
        return (
            model._base_manager.filter(id=default, job_id=environment.id).first()
            if default
            else None
        )
    try:
        found = model._base_manager.filter(
            id=value, job_id=environment.id, deleted=False
        ).first()
    except (ValueError, DjangoValidationError):
        found = None
    if found is None:
        raise not_pickable(piece, job_id=environment.id, reason=PICK_OUT_OF_LINEAGE)
    return found


def resolve_versions(
    environment: HostedHarnessJob, query: Mapping[str, Any]
) -> tuple[AgentVersion | None, Any, Any]:
    """The agent, environment and suite versions a request names, each the environment's default when not named.
    An agent version is this environment's only by the rule readiness and runs use (its workspace, organization,
    agent and, for a shared agent, its own lineage); an environment or suite version only when this environment
    holds it, saved or not. Refuses as a run's pick does (422 `version_not_pickable`, naming the piece), and for an
    id that is not one."""
    from simulate.services.harness_readiness.report import require_environments_agent

    agent_id = query.get("agent_version_id") or None
    if agent_id is not None:
        try:
            require_environments_agent(environment, agent_id)
        except HostedHarnessError as exc:
            # Its reason is already logged where the refusal was decided.
            raise not_pickable("agent") from exc
        except (ValueError, DjangoValidationError) as exc:
            # Not an agent version id at all.
            raise not_pickable(
                "agent", job_id=environment.id, reason=PICK_OUT_OF_LINEAGE
            ) from exc
    agent_id = agent_id or environment.agent_version_id
    agent = (
        AgentVersion.no_workspace_objects.filter(id=agent_id).first()
        if agent_id
        else None
    )
    return (
        agent,
        _environment_piece(
            "environment",
            HarnessEnvironmentVersion,
            environment,
            query.get("environment_version_id"),
            environment.environment_version_id,
        ),
        _environment_piece(
            "suite",
            HarnessSuiteVersion,
            environment,
            query.get("suite_version_id"),
            environment.suite_version_id,
        ),
    )


def _last_change(
    environment: HostedHarnessJob, suite_version: Any, environment_version: Any
) -> Any:
    from django.db.models import Max

    proved = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version=suite_version, environment_version=environment_version
        )
        .values_list("updated_at", flat=True)
        .first()
    )
    archived = HostedHarnessScenario.no_workspace_objects.filter(
        job=environment
    ).aggregate(newest=Max("archived_at"))["newest"]
    return max((one for one in (proved, archived) if one is not None), default=None)


class ValidateAnswer(TypedDict, total=False):
    """Validate scenarios' answer: `validating` with its job, `ready` when proofs are fresh, or `unavailable`."""

    state: Required[Literal["validating", "ready", "unavailable"]]
    job_id: str | None
    deadline_at: str | None
    finished_at: str
    message: str


class ValidationStatus(TypedDict):
    state: Literal["validating", "finished", "failed", "unavailable"]
    job_id: str
    deadline_at: str
    finished_at: str | None
    proofs_recorded: bool
    message: str | None
    # How many of the pair's cases hold a proof made with this agent version on these versions, of how many.
    proved: int
    total: int


# A case held for one of these has no proof of its own on the pair yet: never proved, not reached, or proved with
# another agent version. Validate proves these; a case whose proof ran keeps it until its content or versions change.
UNPROVED_REASONS = VALIDATION_SETTLES | {
    "tools_unread",
    "proofs_unread",
    "validation_unavailable",
}
# How long a validation's progress counts are kept between polls of a large suite.
PROGRESS_CACHE_SECONDS = 10


def cases_to_prove(
    environment: HostedHarnessJob,
    agent: Any,
    environment_version: Any,
    suite_version: Any,
) -> tuple[list[str], int]:
    """The pair's cases without a proof of their own for this agent version, and how many cases it holds (archived
    ones aside). A case proved only the older way (a legacy proof, or one that is not format 2) counts as not proved,
    so a Validate brings it up to date; it keeps running as it does until then."""
    needed, live = _to_prove(environment, agent, environment_version, suite_version)
    return needed, len(live)


def _to_prove(
    environment: HostedHarnessJob,
    agent: Any,
    environment_version: Any,
    suite_version: Any,
) -> tuple[list[str], dict[str, LifecycleView]]:
    """``cases_to_prove``'s cases, with the lifecycle of every case not archived."""
    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_scenario_lifecycle import scenario_lifecycle

    views = scenario_lifecycle(
        environment,
        suite_version=suite_version,
        environment_version=environment_version,
        agent_version_id=getattr(agent, "id", agent),
    )
    proofs = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version=suite_version, environment_version=environment_version
        )
        .values_list("proofs", flat=True)
        .first()
    ) or {}
    live = {key: view for key, view in views.items() if view["state"] != "archived"}
    needed = sorted(
        key
        for key, view in live.items()
        if (view["state"] == "draft" and view["reason"] in UNPROVED_REASONS)
        or view.get("legacy")
        or (isinstance(proofs.get(key), dict) and proofs[key].get("format") != 2)
    )
    return needed, live


# A Validate of the cases not yet proved that has none to prove says why, naming at most this many held reasons.
HELD_REASONS_SHOWN = 2
NOTHING_TO_PROVE = "Nothing to validate: every case is proved on these versions."


def nothing_to_prove(live: Mapping[str, LifecycleView]) -> str:
    """Why a Validate of the cases not yet proved has none: each case not proved is held for what its last check
    found, or for a change, and validating it again as it is would not change that."""
    from simulate.services.harness_scenario_lifecycle import UNKNOWN_REASON_TEXT

    held = [view for view in live.values() if view["state"] == "draft"]
    if not held:
        return NOTHING_TO_PROVE
    reasons = Counter(view["reason_text"] or UNKNOWN_REASON_TEXT for view in held)
    shown = [
        f"{text.rstrip('.')}." if count == 1 else f"{text.rstrip('.')} ({count} cases)."
        for text, count in reasons.most_common(HELD_REASONS_SHOWN)
    ]
    if len(reasons) > HELD_REASONS_SHOWN:
        shown.append(f"And {len(reasons) - HELD_REASONS_SHOWN} other reasons.")
    cases = (
        "the case not proved is"
        if len(held) == 1
        else f"the {len(held)} cases not proved are"
    )
    return (
        f"Nothing to validate: {cases} held for a reason validating again would not change. "
        "Open a case to fix it, then validate it from there. " + " ".join(shown)
    )


ARCHIVE_KEYS_MAX = 50


BulkArchiveSkipCode = Literal[
    "scenario_archived", "scenario_unsaved", "scenario_not_found"
]


class LifecycleAnswer(TypedDict):
    """An archive's or a restore's answer: the case's lifecycle after it, and on restore whether it runs at once."""

    scenario_key: str
    lifecycle: LifecycleView
    live: NotRequired[bool]


class BulkArchiveSkipped(TypedDict):
    scenario_key: str
    code: BulkArchiveSkipCode
    message: str


class BulkArchiveAnswer(TypedDict):
    archived: list[LifecycleAnswer]
    skipped: list[BulkArchiveSkipped]


class ScenarioRevision(TypedDict):
    revision: int
    digest: str
    # A version number is null only for a version saved before versions were numbered.
    suite_versions: list[int | None]
    first_suite_version: int | None
    changed_fields: list[str]
    lifecycle_on_default_environment: NotRequired[LifecycleView | None]


class ScenarioRevisions(TypedDict):
    scenario_key: str
    revisions: list[ScenarioRevision]
    truncated: bool


class NotActiveCase(TypedDict):
    scenario_key: str
    reason: str | None
    reason_text: str | None


class SourceChange(TypedDict):
    """One cited rule or file that changed, its text before and after, and the cases that cite it."""

    kind: str
    ref: str
    before: str | None
    after: str | None
    cited_by: list[str]


class SourceChanges(TypedDict):
    from_version: int | None
    to_version: int | None
    changes: list[SourceChange]
    truncated: bool


def validate_scenarios(
    environment: HostedHarnessJob, body: Mapping[str, Any]
) -> tuple[ValidateAnswer, int]:
    """Start proving every scenario of the pair; ``(body, status)``. A live job is reported, never
    refused; "proofs already exist" never skips one, unless the caller asks with ``if_fresh``."""
    from simulate.services.harness_versioning import validation

    keys = body.get("keys")
    # The person named the cases (or all of them): those are proved again, proof or not, and the progress counts them.
    asked = keys is not None or bool(body.get("reprove_all"))
    if keys is not None and (
        not isinstance(keys, list)
        or not keys
        or len(keys) > VALIDATE_KEYS_MAX
        or not all(isinstance(one, str) and _KEY_SHAPE.fullmatch(one) for one in keys)
    ):
        raise _error(
            "keys_invalid",
            f"keys must be 1 to {VALIDATE_KEYS_MAX} scenario keys of letters, digits and ._:-",
            400,
        )
    agent, environment_version, suite_version = resolve_versions(environment, body)
    if agent is None or environment_version is None or suite_version is None:
        raise _error(
            "cannot_validate",
            "This agent version can't be validated here: the environment has no versions",
            422,
        )
    if not validation.can_validate(environment, agent.id):
        raise _error(
            "cannot_validate",
            "This agent version can't be validated here: validation is not enabled for it",
            422,
        )
    refuse_ungradable_suite_version(suite_version, environment_version, keys=keys)
    if body.get("if_fresh") and keys is None:
        newest = (
            HostedHarnessJob.no_workspace_objects.filter(
                environment_id=environment.id,
                suite_version=suite_version,
                environment_version=environment_version,
                agent_version_id=agent.id,
                state=HostedHarnessJob.State.COMPLETED,
                payload__metadata__scenario_proving__in=["only", "with_certify"],
            )
            .order_by("-updated_at")
            .first()
        )
        changed = _last_change(environment, suite_version, environment_version)
        if (
            newest is not None
            and (changed is None or newest.updated_at >= changed)
            and ((newest.payload or {}).get("metadata") or {}).get(
                "scenario_proofs_recorded"
            )
            is True
        ):
            reached, total = _proof_progress(environment, newest, whole_suite=True)
            if reached == total:
                return ValidateAnswer(
                    state="ready",
                    job_id=str(newest.id),
                    finished_at=newest.updated_at.isoformat(),
                ), 200
    if keys is None and not body.get("reprove_all"):
        # Only what has no proof of its own yet: a check the window stopped carries on where it stopped.
        needed, live = _to_prove(environment, agent, environment_version, suite_version)
        if not needed:
            return ValidateAnswer(state="ready", message=nothing_to_prove(live)), 200
        keys = needed if len(needed) < len(live) else None
    started = validation.start_validation(
        environment,
        agent,
        environment_version,
        suite_version,
        purpose="prove",
        scenario_keys=keys,
    )
    if started is None:
        raise _error(
            "cannot_validate",
            "This agent version can't be validated here: validation is not available",
            422,
        )
    if started.state == validation.CHECK_UNAVAILABLE:
        return ValidateAnswer(
            state="unavailable", message=validation.UNAVAILABLE_REASON
        ), 200
    job = started.job
    if asked and job is not None:
        _mark_asked(job, keys)
    deadline = validation.check_deadline(job) if job is not None else None
    return ValidateAnswer(
        state="validating",
        job_id=str(job.id) if job is not None else None,
        deadline_at=deadline.isoformat() if deadline is not None else None,
    ), 202


# On a validation the person scoped: its progress counts the cases it was asked to prove, as this job reaches them.
PROVING_ASKED = "proving_asked"


def _mark_asked(job: HostedHarnessJob, keys: list[str] | None) -> None:
    """Mark the job as proving what was asked, when it proves exactly that (a check already running for another
    scope keeps its own count)."""
    metadata = (job.payload or {}).get("metadata") or {}
    if (metadata.get("scenario_keys") or None) != (list(keys) if keys else None):
        return
    HostedHarnessJob.no_workspace_objects.filter(id=job.id).update(
        payload={**job.payload, "metadata": {**metadata, PROVING_ASKED: True}}
    )
    job.payload = {**job.payload, "metadata": {**metadata, PROVING_ASKED: True}}


def _proof_progress(
    environment: HostedHarnessJob, job: HostedHarnessJob, *, whole_suite: bool = False
) -> tuple[int, int]:
    """Count cases reached by this job for its agent: its requested keys, or all non-archived suite members
    when checking suite-wide freshness."""
    from simulate.models import HarnessSuiteValidation
    from simulate.services.harness_versioning.versions import OTHER_AGENTS, suite_cases

    metadata = (job.payload or {}).get("metadata") or {}
    scope = (
        [] if whole_suite else list(dict.fromkeys(metadata.get("scenario_keys") or []))
    )
    # A job with no suite version has no cases to count beyond any it names.
    if not scope and job.suite_version is not None:
        archived = set(
            HostedHarnessScenario.no_workspace_objects.filter(
                job=environment, archived_at__isnull=False
            ).values_list("scenario_key", flat=True)
        )
        scope = [
            key for key, _, _ in suite_cases(job.suite_version) if key not in archived
        ]
    proofs = (
        HarnessSuiteValidation.no_workspace_objects.filter(
            suite_version_id=job.suite_version_id,
            environment_version_id=job.environment_version_id,
        )
        .values_list("proofs", flat=True)
        .first()
    ) or {}

    def reached(entry: object) -> bool:
        if not isinstance(entry, Mapping):
            return False
        own = entry
        if str(entry.get("agent_version_id")) != str(job.agent_version_id):
            own = (entry.get(OTHER_AGENTS) or {}).get(str(job.agent_version_id)) or {}
        return (
            str(own.get("job_id")) == str(job.id)
            and own.get("blocked_reason") != "validation_incomplete"
        )

    return sum(1 for key in scope if reached(proofs.get(key))), len(scope)


def check_ending(job: HostedHarnessJob) -> tuple[Literal["unavailable", "failed"], str]:
    """How a validation that neither runs nor completed ended: on our side, or failed by the pairing; and why."""
    from simulate.services.harness_versioning import validation

    if validation.ended_on_our_side(job):
        return "unavailable", validation.UNAVAILABLE_REASON
    return "failed", validation.failed_reason(job.failure or {})


def validation_status(environment: HostedHarnessJob, job_id: Any) -> ValidationStatus:
    from simulate.services.harness_versioning import validation

    job = HostedHarnessJob.no_workspace_objects.filter(
        id=job_id, environment_id=environment.id, payload__metadata__certify_only=True
    ).first()
    if job is None:
        raise _error(
            "job_not_found", "No validation of this environment has that id", 404
        )
    metadata = (job.payload or {}).get("metadata") or {}
    recorded = metadata.get("scenario_proofs_recorded") is True
    state: Literal["validating", "finished", "failed", "unavailable"]
    if validation.is_live(job):
        state, message, finished = "validating", None, None
        recorded = False
    elif job.state == HostedHarnessJob.State.COMPLETED:
        state, finished = "finished", job.updated_at.isoformat()
        message = None if recorded else NO_RESULTS
    else:
        (state, message), finished = check_ending(job), job.updated_at.isoformat()
    # Polled every few seconds while a large suite is proved: counted at most once per interval while it runs, and
    # afresh once it ends.
    counted = (
        cache.get(f"harness-validation-progress:{job.id}")
        if state == "validating"
        else None
    )
    if counted is None and metadata.get(PROVING_ASKED):
        counted = _proof_progress(environment, job)
    if counted is None:
        needed, total = cases_to_prove(
            environment,
            job.agent_version_id,
            job.environment_version,
            job.suite_version,
        )
        counted = (total - len(needed), total)
        cache.set(
            f"harness-validation-progress:{job.id}", counted, PROGRESS_CACHE_SECONDS
        )
    return ValidationStatus(
        state=state,
        job_id=str(job.id),
        deadline_at=validation.check_deadline(job).isoformat(),
        finished_at=finished,
        proofs_recorded=recorded,
        message=message,
        proved=counted[0],
        total=counted[1],
    )


class RunningValidation(TypedDict):
    """The default pair's validation still running, and what a Validate of the cases not yet proved would do."""

    job_id: str | None
    # The cases it proves; None when it proves every case.
    scenario_keys: list[str] | None
    to_prove: int
    message: str | None


def live_validation(environment: HostedHarnessJob) -> HostedHarnessJob | None:
    """The validation still running on the environment's default pair, if any; a check that only reads the
    agent's tools proves no scenario, so it is not one."""
    from simulate.models import HarnessAssembledBundle
    from simulate.services.harness_versioning import validation

    agent, environment_version, suite_version = resolve_versions(environment, {})
    if agent is None or environment_version is None or suite_version is None:
        return None
    bundles = HarnessAssembledBundle._base_manager.filter(
        job_id=environment.id,
        agent_version_id=agent.id,
        environment_version_id=environment_version.id,
        suite_version_id=suite_version.id,
    ).values_list("id", flat=True)
    return next(
        (
            one
            for one in (
                validation.live_check(bundle, reading=False) for bundle in bundles
            )
            if one is not None
        ),
        None,
    )


VALIDATION_RUNNING = (
    "A validation of these scenarios is running. Wait for it to finish, then save."
)


def validation_running() -> HostedHarnessError:
    """The refusal of a Save while a validation it depends on still runs; asking again once it ends works."""
    return _error("validation_running", VALIDATION_RUNNING, 409, retryable=True)


def require_no_validation(environment: HostedHarnessJob) -> None:
    """Refuse a Save while a validation of the default pair runs: the Save moves the defaults, and what the
    validation proves would land on the versions it left behind."""
    if live_validation(environment) is not None:
        raise validation_running()


def running_validation(environment: HostedHarnessJob) -> RunningValidation:
    """The validation still running on the default pair, the one a Validate press would return, so a page opened
    after it started follows it, with how many cases it proves; with none running, how many cases a Validate of those
    not yet proved would prove, saying why when none."""
    agent, environment_version, suite_version = resolve_versions(environment, {})
    if agent is None or environment_version is None or suite_version is None:
        return RunningValidation(
            job_id=None, scenario_keys=None, to_prove=0, message=None
        )
    job = live_validation(environment)
    needed, live = _to_prove(environment, agent, environment_version, suite_version)
    if job is not None:
        # A Re-prove all, or a press naming its cases, proves them whatever their proofs say.
        keys = list(
            ((job.payload or {}).get("metadata") or {}).get("scenario_keys") or []
        )
        return RunningValidation(
            job_id=str(job.id),
            scenario_keys=keys or None,
            to_prove=len(keys) or len(live),
            message=None,
        )
    return RunningValidation(
        job_id=None,
        scenario_keys=None,
        to_prove=len(needed),
        message=None if needed else nothing_to_prove(live),
    )


def _matches_scenario_key(stored_key: str, requested_key: str) -> bool:
    """Match a scenario key exactly, falling back to normalized tokens without `/`."""
    if stored_key == requested_key:
        return True
    if "/" in stored_key or "/" in requested_key:
        return False
    from simulate.services.harness_starting_records import scenario_token

    return scenario_token(stored_key) == scenario_token(requested_key)


def _row(environment: HostedHarnessJob, key: str) -> HostedHarnessScenario | None:
    rows = list(
        HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, deleted=False
        )
    )
    exact = next((row for row in rows if row.scenario_key == key), None)
    if exact is not None:
        return exact
    if "/" in key:
        return None
    return next(
        (row for row in rows if _matches_scenario_key(row.scenario_key, key)),
        None,
    )


def _suite_now(environment: HostedHarnessJob) -> list[dict[str, Any]]:
    from simulate.services.harness_versioning.drafts import edit_sides
    from simulate.services.harness_versioning.versions import suite_documents

    return [dict(one) for one in suite_documents(edit_sides(environment)["suite"])]


def _lifecycle_of(environment: HostedHarnessJob, key: str) -> LifecycleView:
    from simulate.services.harness_scenario_lifecycle import (
        in_draft_view,
        scenario_lifecycle,
    )

    environment.refresh_from_db()
    views = scenario_lifecycle(
        environment,
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
        keys=[key],
    )
    return views.get(key) or in_draft_view()


def archived_snapshot(row: HostedHarnessScenario) -> tuple[dict[str, Any], str | None]:
    """New rows store [document, immutable folder key]; older rows hold just the document."""
    snapshot = row.archived_content
    if isinstance(snapshot, list):
        document, folder_key = snapshot
    else:
        document, folder_key = snapshot or {}, None
    if (
        isinstance(document, dict)
        and row.surface_task is not None
        and "surface_task" not in document
    ):
        document = {**document, "surface_task": row.surface_task}
    return document, folder_key


def _prepare_archive_snapshots(
    environment: HostedHarnessJob,
    candidate_rows: list[HostedHarnessScenario],
) -> dict[str, list[Any]]:
    """Pack and upload content-addressed folder archives outside any DB row lock."""
    from simulate.services.harness_starting_records import scenario_token
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning.drafts import (
        archived_folder_files,
        edit_side,
        scenario_folder_files,
    )
    from simulate.services.harness_versioning.versions import suite_documents

    if not candidate_rows:
        return {}
    files, _ = edit_side(environment, "suite")
    suite_docs = suite_documents(files)
    suite_by_key = {
        str(one.get("scenario_key")): one
        for one in suite_docs
        if isinstance(one.get("scenario_key"), str)
    }
    suite_by_token = {
        scenario_token(one.get("scenario_key")): one
        for one in suite_docs
        if "/" not in str(one.get("scenario_key") or "")
    }

    def _suite_doc(scenario_key: str) -> dict[str, Any] | None:
        found = suite_by_key.get(scenario_key)
        if found is not None or "/" in scenario_key:
            return found
        return suite_by_token.get(scenario_token(scenario_key))

    missing_keys = [
        row.scenario_key
        for row in candidate_rows
        if _suite_doc(row.scenario_key) is None
    ]
    fallback_members = (
        dict(
            HarnessSuiteMember.no_workspace_objects.filter(
                suite_version_id=environment.suite_version_id,
                scenario_key__in=missing_keys,
            ).values_list("scenario_key", "content")
        )
        if missing_keys and environment.suite_version_id
        else {}
    )
    snapshots: dict[str, list[Any]] = {}
    for row in candidate_rows:
        content = _suite_doc(row.scenario_key)
        if content is None:
            content = dict(fallback_members.get(row.scenario_key) or {})
            folder = archived_folder_files(environment, row.scenario_key)
        else:
            content = dict(content)
            folder = scenario_folder_files(files, row.scenario_key)
        if row.surface_task is not None and "surface_task" not in content:
            content["surface_task"] = row.surface_task
        body = archives.pack_archive(folder)
        folder_key = archives.suite_key(
            environment.organization_id, environment.id, body
        )
        archives.put_archive(folder_key, body)
        snapshots[row.scenario_key] = [content, folder_key]
    return snapshots


def _suite_snapshot_marker(
    environment: HostedHarnessJob,
) -> tuple[Any, Any, int, str]:
    """State stamp of the suite files `_prepare_archive_snapshots` reads."""
    from simulate.services.harness_versioning.drafts import fresh_draft

    draft = fresh_draft(environment, "suite")
    return (
        environment.suite_version_id,
        draft.id if draft is not None else None,
        draft.revision if draft is not None else 0,
        str(getattr(draft, "archive_object_key", "") or "")
        if draft is not None
        else "",
    )


def _rows_for_keys(
    environment: HostedHarnessJob, keys: Iterable[str]
) -> dict[str, HostedHarnessScenario]:
    rows = list(
        HostedHarnessScenario.no_workspace_objects.filter(
            job=environment, deleted=False
        )
    )
    by_exact = {row.scenario_key: row for row in rows}
    found: dict[str, HostedHarnessScenario] = {}
    for key in keys:
        exact = by_exact.get(key)
        if exact is not None:
            found[key] = exact
            continue
        if "/" in key:
            continue
        matched = next(
            (row for row in rows if _matches_scenario_key(row.scenario_key, key)),
            None,
        )
        if matched is not None:
            found[key] = matched
    return found


def archive_scenario(
    environment: HostedHarnessJob, key: str, *, reason: str, user: Any
) -> LifecycleAnswer:
    """Take a case out of future selection, keeping its identity, runs and evidence."""
    from simulate.services.harness_versioning import read as version_reads
    from simulate.services.harness_versioning.drafts import draft_rows
    from simulate.services.harness_versioning.versions import lock_environment
    from simulate.services.public_benchmarks import assert_benchmark_mutable

    assert_benchmark_mutable(environment)
    version_reads.require_versioning()
    pre_marker = _suite_snapshot_marker(environment)
    candidate = _row(environment, key)
    prepacked = (
        _prepare_archive_snapshots(environment, [candidate])
        if candidate is not None and candidate.archived_at is None
        else {}
    )
    with transaction.atomic():
        locked = lock_environment(environment)
        if _suite_snapshot_marker(locked) != pre_marker:
            prepacked = {}
        row = _row(locked, key)
        drafted = draft_rows(locked)
        if row is None:
            added = any(
                _matches_scenario_key(one.scenario_key, key)
                and one.draft_change == "added"
                for one in drafted or []
            )
            if added:
                raise _error(
                    "scenario_unsaved",
                    "This scenario isn't saved yet; remove it instead.",
                    409,
                )
            raise _error(
                "scenario_not_found", "No scenario of that key in this environment", 404
            )
        if row.archived_at is not None:
            raise _error("scenario_archived", "This scenario is already archived", 409)
        snapshot = prepacked.get(row.scenario_key)
        if snapshot is None:
            snapshot = _prepare_archive_snapshots(locked, [row])[row.scenario_key]
        now = timezone.now()
        row.archived_at = now
        row.archived_by = user if getattr(user, "is_authenticated", False) else None
        row.archive_reason = (reason or "")[:255]
        row.archived_content = snapshot
        row.updated_at = now
        row.save(
            update_fields=[
                "archived_at",
                "archived_by",
                "archive_reason",
                "archived_content",
                "updated_at",
            ]
        )
        from simulate.services.harness_named_suites import (
            remove_scenarios_from_named_suites,
        )

        remove_scenarios_from_named_suites(
            environment=locked,
            scenario_keys=[row.scenario_key],
            removed_at=now,
        )
    logger.info(
        "harness_scenario_archived",
        environment_id=str(environment.id),
        scenario_key=row.scenario_key,
    )
    return LifecycleAnswer(
        scenario_key=row.scenario_key,
        lifecycle=_lifecycle_of(environment, row.scenario_key),
    )


def archive_scenarios(
    environment: HostedHarnessJob, keys: Iterable[str], *, reason: str, user: Any
) -> BulkArchiveAnswer:
    """Archive up to ``ARCHIVE_KEYS_MAX`` scenarios in one transaction with per-key skips."""
    from simulate.services.harness_scenario_lifecycle import (
        in_draft_view,
        scenario_lifecycle,
    )
    from simulate.services.harness_versioning import read as version_reads
    from simulate.services.harness_versioning.drafts import draft_rows
    from simulate.services.harness_versioning.versions import lock_environment
    from simulate.services.public_benchmarks import assert_benchmark_mutable

    assert_benchmark_mutable(environment)
    version_reads.require_versioning()
    wanted = list(dict.fromkeys(str(one) for one in keys if str(one).strip()))
    if not wanted or len(wanted) > ARCHIVE_KEYS_MAX:
        raise _error(
            "keys_invalid",
            f"Pick between 1 and {ARCHIVE_KEYS_MAX} scenarios to archive",
            400,
        )

    pre_marker = _suite_snapshot_marker(environment)
    pre_rows = _rows_for_keys(environment, wanted)
    live_by_pk = {row.pk: row for row in pre_rows.values() if row.archived_at is None}
    live_candidates = list(live_by_pk.values())
    prepacked = _prepare_archive_snapshots(environment, live_candidates)

    archived_keys: list[str] = []
    skipped: list[BulkArchiveSkipped] = []
    with transaction.atomic():
        locked = lock_environment(environment)
        if _suite_snapshot_marker(locked) != pre_marker:
            prepacked = {}
        drafted = draft_rows(locked) or []
        added_keys = [
            one.scenario_key for one in drafted if one.draft_change == "added"
        ]
        rows_by_key = _rows_for_keys(locked, wanted)
        now = timezone.now()
        actor = user if getattr(user, "is_authenticated", False) else None
        cleaned_reason = (reason or "")[:255]
        to_update: list[HostedHarnessScenario] = []
        seen_archived_ids: set[Any] = set()
        for key in wanted:
            row = rows_by_key.get(key)
            if row is None:
                if any(_matches_scenario_key(added, key) for added in added_keys):
                    skipped.append(
                        BulkArchiveSkipped(
                            scenario_key=key,
                            code="scenario_unsaved",
                            message="This scenario isn't saved yet; remove it instead.",
                        )
                    )
                else:
                    skipped.append(
                        BulkArchiveSkipped(
                            scenario_key=key,
                            code="scenario_not_found",
                            message="No scenario of that key in this environment",
                        )
                    )
                continue
            if row.archived_at is not None or row.pk in seen_archived_ids:
                skipped.append(
                    BulkArchiveSkipped(
                        scenario_key=key,
                        code="scenario_archived",
                        message="This scenario is already archived",
                    )
                )
                continue
            to_update.append(row)
            seen_archived_ids.add(row.pk)
            archived_keys.append(row.scenario_key)
        unpacked = [row for row in to_update if row.scenario_key not in prepacked]
        if unpacked:
            prepacked.update(_prepare_archive_snapshots(locked, unpacked))
        for row in to_update:
            row.archived_at = now
            row.archived_by = actor
            row.archive_reason = cleaned_reason
            row.archived_content = prepacked[row.scenario_key]
            row.updated_at = now
        if to_update:
            HostedHarnessScenario.no_workspace_objects.bulk_update(
                to_update,
                [
                    "archived_at",
                    "archived_by",
                    "archive_reason",
                    "archived_content",
                    "updated_at",
                ],
            )
            from simulate.services.harness_named_suites import (
                remove_scenarios_from_named_suites,
            )

            remove_scenarios_from_named_suites(
                environment=locked,
                scenario_keys=archived_keys,
                removed_at=now,
            )

    environment.refresh_from_db()
    views = (
        scenario_lifecycle(
            environment,
            suite_version=environment.suite_version,
            environment_version=environment.environment_version,
            keys=archived_keys,
        )
        if archived_keys
        else {}
    )
    if archived_keys:
        logger.info(
            "harness_scenarios_bulk_archived",
            environment_id=str(environment.id),
            count=len(archived_keys),
            skipped=len(skipped),
        )
    return BulkArchiveAnswer(
        archived=[
            LifecycleAnswer(
                scenario_key=key, lifecycle=views.get(key) or in_draft_view()
            )
            for key in archived_keys
        ],
        skipped=skipped,
    )


def restore_scenario(
    environment: HostedHarnessJob, key: str, *, user: Any
) -> LifecycleAnswer:
    """Bring an archived case back. One still in the saved suite runs again at once with its own
    lifecycle; one a Save already left out goes back into the suite draft and reads Draft until saved."""
    from simulate.services.harness_scenario_lifecycle import in_draft_view
    from simulate.services.harness_versioning import archives
    from simulate.services.harness_versioning import read as version_reads
    from simulate.services.harness_versioning.drafts import archived_folder_files
    from simulate.services.harness_versioning.versions import lock_environment
    from simulate.services.public_benchmarks import assert_benchmark_mutable

    assert_benchmark_mutable(environment)
    version_reads.require_versioning()
    with transaction.atomic():
        locked = lock_environment(environment)
        row = _row(locked, key)
        if row is None:
            raise _error(
                "scenario_not_found", "No scenario of that key in this environment", 404
            )
        if row.archived_at is None:
            raise _error("scenario_not_archived", "This scenario is not archived", 409)
        content, folder_key = archived_snapshot(row)
        content = dict(content)
        content["scenario_key"] = row.scenario_key
        # Cleared first: Save refuses a new scenario that takes an archived key.
        row.archived_at = None
        row.archived_by = None
        row.archive_reason = ""
        row.archived_content = None
        row.save(
            update_fields=[
                "archived_at",
                "archived_by",
                "archive_reason",
                "archived_content",
                "updated_at",
            ]
        )
        live = HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=locked.suite_version_id, scenario_key=row.scenario_key
        ).exists()
        if not live:
            _write(
                locked,
                [*_suite_now(locked), content],
                user=user,
                restored_files=(
                    archives.read_archive(archives.get_archive(folder_key))
                    if folder_key is not None
                    else archived_folder_files(locked, row.scenario_key)
                ),
            )
    logger.info(
        "harness_scenario_restored",
        environment_id=str(environment.id),
        scenario_key=row.scenario_key,
        live=live,
    )
    return LifecycleAnswer(
        scenario_key=row.scenario_key,
        live=live,
        lifecycle=_lifecycle_of(environment, row.scenario_key)
        if live
        else in_draft_view(),
    )


def scenario_revisions(environment: HostedHarnessJob, key: str) -> ScenarioRevisions:
    """Each distinct content of a case across the environment's active suite versions, newest first."""
    from simulate.services.harness_scenario_lifecycle import scenario_lifecycle

    members = list(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version__job_id=environment.id,
            suite_version__status="active",
            suite_version__deleted=False,
            scenario_key=key,
        )
        .order_by("suite_version__version_number")
        .values_list("suite_version__version_number", "suite_version_id", "content")
    )
    if not members and _row(environment, key) is None:
        raise _error(
            "scenario_not_found", "No scenario of that key in this environment", 404
        )
    revisions: list[ScenarioRevision] = []
    # The suite version each revision first appeared in, read back below.
    first_suites: list[Any] = []
    previous: Mapping[str, Any] | None = None
    for number, suite_id, content in members:
        content = content if isinstance(content, Mapping) else {}
        digest = canonical_digest(content)
        if revisions and revisions[-1]["digest"] == digest:
            revisions[-1]["suite_versions"].append(number)
            continue
        changed = sorted(
            name
            for name in set(content) | set(previous or {})
            if previous is not None and content.get(name) != previous.get(name)
        )
        revisions.append(
            ScenarioRevision(
                revision=len(revisions) + 1,
                digest=digest,
                suite_versions=[number],
                first_suite_version=number,
                changed_fields=changed,
            )
        )
        first_suites.append(suite_id)
        previous = content
    truncated = len(revisions) > REVISIONS_MAX
    # The limit applies first: only the newest revisions, the ones returned, have a lifecycle worked out.
    shown = list(zip(revisions, first_suites, strict=True))[-REVISIONS_MAX:]
    suites = HarnessSuiteVersion._base_manager.in_bulk(
        [suite_id for _, suite_id in shown]
    )
    environment_version = environment.environment_version
    for one, suite_id in shown:
        views = scenario_lifecycle(
            environment,
            suite_version=suites.get(suite_id),
            environment_version=environment_version,
            keys=[key],
        )
        one["lifecycle_on_default_environment"] = views.get(key)
    return ScenarioRevisions(
        scenario_key=key,
        revisions=[one for one, _ in reversed(shown)],
        truncated=truncated,
    )


def not_active(environment: HostedHarnessJob) -> list[NotActiveCase]:
    """The cases of the default suite that are not Active on the new defaults, for the Save response."""
    from simulate.services.harness_scenario_lifecycle import scenario_lifecycle

    environment.refresh_from_db()
    views = scenario_lifecycle(
        environment,
        suite_version=environment.suite_version,
        environment_version=environment.environment_version,
    )
    return [
        NotActiveCase(
            scenario_key=key, reason=view["reason"], reason_text=view["reason_text"]
        )
        for key, view in views.items()
        if view["state"] not in ("active", "archived")
    ]


SOURCE_CHANGES_MAX = 200
TEXT_PREVIEW = 2000


def _file_texts(version: Any, paths: set[str]) -> dict[str, str | None]:
    from simulate.services.harness_scenario_sources import file_bodies

    texts: dict[str, str | None] = {}
    for path, body in file_bodies(version, paths).items():
        try:
            texts[path] = body.decode("utf-8")[:TEXT_PREVIEW]
        except UnicodeDecodeError:
            texts[path] = None
    return texts


def source_changes(environment: HostedHarnessJob, version_id: Any) -> SourceChanges:
    """What changed between an environment version and its parent in the rules and files the
    default suite cites, each with the cases that cite it."""
    from simulate.services.harness_scenario_lifecycle import (
        changed_refs,
        parent_version_documents,
        rule_pair,
        rules_of,
    )
    from simulate.services.harness_scenario_sources import normalise
    from simulate.services.harness_versioning.review_items import rule_key

    version = HarnessEnvironmentVersion._base_manager.filter(
        id=version_id, job_id=environment.id, deleted=False
    ).first()
    if version is None:
        raise _error("version_not_found", "no such version in this environment", 404)
    parent_documents = parent_version_documents(version) or {}
    parent = (
        HarnessEnvironmentVersion._base_manager.filter(id=version.parent_id).first()
        if version.parent_id
        else None
    )
    contents = dict(
        HarnessSuiteMember.no_workspace_objects.filter(
            suite_version_id=environment.suite_version_id
        ).values_list("scenario_key", "content")
    )
    changed = (
        changed_refs(version, contents, parent_documents=parent_documents)
        if parent
        else {}
    )
    new_rules, old_rules = (
        rules_of(version.documents or {}),
        rules_of(parent_documents),
    )
    by_change: dict[tuple[str, str], SourceChange] = {}
    files: set[str] = set()
    for key, refs in changed.items():
        for source in (contents.get(key) or {}).get("sources") or []:
            if not isinstance(source, Mapping):
                continue
            kind, ref = str(source.get("kind")), str(source.get("ref") or "")
            if kind == "rule":
                # A case's `rule:<n>` numbers its own sources, so each rule is read by the texts it names in the
                # two versions, as `changed_refs` reads it, and grouped by them; the same text in both is no change.
                before, after = rule_pair(
                    str(source.get("quote") or ""),
                    old_rules,
                    new_rules,
                    version.documents or {},
                    parent_documents,
                )
                if before == after:
                    continue
                ref = f"rule-{rule_key(after or before or normalise(source.get('quote')))}"
                group = (kind, ref)
            elif ref not in refs:
                continue
            else:
                before = after = None
                group = (kind, ref)
                files.add(file_path(ref))
            entry = by_change.setdefault(
                group,
                SourceChange(
                    kind=kind, ref=ref, before=before, after=after, cited_by=[]
                ),
            )
            if key not in entry["cited_by"]:
                entry["cited_by"].append(key)
    before_texts = _file_texts(parent, files) if parent else {}
    after_texts = _file_texts(version, files)
    for (kind, ref), entry in by_change.items():
        if kind == "file":
            path = file_path(ref)
            entry["before"] = before_texts.get(path)
            entry["after"] = after_texts.get(path)
    changes = sorted(by_change.values(), key=lambda one: (one["kind"], one["ref"]))
    return SourceChanges(
        from_version=getattr(parent, "version_number", None),
        to_version=version.version_number,
        changes=changes[:SOURCE_CHANGES_MAX],
        truncated=len(changes) > SOURCE_CHANGES_MAX,
    )

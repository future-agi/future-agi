"""The first step of a fix whose run had too few failing cases: the environment's builder
writes variations of each failing case into a suite version private to the fix, one run of
the base version on them keeps the variations it fails, and the fix goes on with those as
targets. The engine never sees this step; its brief holds the result.

AgentFixWorkflow calls ``advance`` until the step is over. The builder's save reaches
``land``, never the environment's drafts or defaults.
"""

import json
import re
import uuid
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import PurePosixPath
from typing import Any

import structlog
from django.conf import settings
from django.db import InterfaceError, OperationalError, transaction
from django.db.models import Q
from django.utils import timezone
from minio.error import S3Error
from urllib3.exceptions import HTTPError

from simulate.models import (
    AgentFixRun,
    HarnessSuiteMember,
    HarnessSuiteVersion,
    HostedHarnessConversation,
    HostedHarnessConversationEvent,
    HostedHarnessConversationMessage,
    HostedHarnessJob,
    HostedHarnessScenario,
)
from simulate.models.harness_versioning import HashKind, VersionOrigin, VersionStatus
from simulate.pydantic_schemas.agent_fix import (
    VARIATIONS_PER_CASE,
    CheckRunRequest,
    FixRequest,
    FixStep,
)
from simulate.selectors.agent_fix import (
    FINISHED_RUN_STATES,
    VARIATIONS_LABEL,
    environment_split_history,
    fresh_draft_pieces,
    resume_segment,
    scenario_results,
    split_seed,
    unlocked_held_back,
    unsaved_changes,
    variations_minutes,
    variations_source_moved,
    written_variations,
)
from simulate.services.agent_fix_engine import start_check_run
from simulate.services.agent_fix_runs import close_fix_run, stop_if_budget_exhausted
from simulate.services.agent_fix_sandbox import claim
from simulate.services.harness_scenarios import pair_scenarios
from simulate.services.harness_versioning import archives, drafts
from simulate.services.harness_versioning.rebuild import hand_back_chat
from simulate.services.harness_versioning.versions import add_members, suite_documents
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_conversation import (
    enqueue_message,
    require_checkpoint_scenarios,
)
from simulate.services.hosted_harness_gateway import _scenario_token
from simulate.services.hosted_harness_ingress import _public_base_url
from simulate.temporal.constants import AGENT_FIX_VARIATIONS_WRITE_MINUTES
from simulate.temporal.types.agent_fix import Observation, VariationsStep
from simulate.utils.websocket_notifications import schedule_epoch_update

logger = structlog.get_logger(__name__)

# What the builder message is from, in the platform's part of its payload.
FIX_ORIGIN = "fix"
FIX_VARIATIONS_COMMAND_KIND = "fix_variations"
# A variation's key as the builder is asked to write it, compared as a token. A builder
# that finds the key taken writes it with a suffix ("-var1-2").
_VARIATION_TOKEN = re.compile(r"(?P<parent>.+)_var(?P<number>[0-9]+)(?:_[0-9]+)?")
_CLAIMED = {
    Observation.WAITING: VariationsStep.WAITING,
    Observation.ENDED: VariationsStep.ENDED,
    Observation.STOPPING: VariationsStep.STOPPING,
}
# How long after the builder's turn ends its save may take to land.
_LANDING_GRACE = timedelta(minutes=3)
# What a later look can outlive: the database or object storage briefly unavailable.
_TRANSIENT = (OperationalError, InterfaceError, S3Error, HTTPError)
# Compact authoring fields inlined per parent so the builder skips reading parent files.
_PARENT_DOCUMENT_FIELDS = (
    "name",
    "folder",
    "use_case",
    "max_turns",
    "keywords",
    "sub_goals",
    "coverage",
    "persona",
    "instruction",
    "solution",
    "fixture",
    "setup_code",
    "ready_code",
    "negative_controls",
    "surface_task",
    "actors",
    "faults",
    "starts_with",
    "pre_run",
    "background_noise",
    "call_direction",
    "caller_awareness",
    "answered_by",
    "voicemail_style",
    "limits",
    "variables",
)
_CORE_PARENT_FIELDS = frozenset(
    {
        "name",
        "folder",
        "use_case",
        "max_turns",
        "keywords",
        "sub_goals",
        "coverage",
        "persona",
        "instruction",
        "solution",
        "setup_code",
        "ready_code",
        "negative_controls",
    }
)
_PRESERVED_CORE_FIELDS = frozenset(
    {
        "name",
        "folder",
        "use_case",
        "max_turns",
        "keywords",
        "sub_goals",
        "coverage",
    }
)
_CORE_OMIT_ORDER = (
    "ready_code",
    "setup_code",
    "solution",
    "negative_controls",
    "persona",
    "instruction",
)
_MAX_PARENT_DOCUMENT_CHARS = 16_000
_MAX_AUX_STRING_CHARS = 512
_MAX_CORE_STRING_CHARS = 4_000
_DATA_URI_BASE64 = re.compile(r"^data:[^;,\s]+;base64,[A-Za-z0-9+/=\s]+$")
_NON_ALNUM = re.compile(r"[^a-z0-9]+")


def _without_variations(
    parents: Mapping[str, list[str]], variations: Mapping[str, str]
) -> list[str]:
    """The failing cases the builder wrote no usable variation of."""
    varied = set(variations.values())
    return [key for key in parents if key not in varied]


def is_fix_command(command: HostedHarnessConversationMessage | None) -> bool:
    """Whether a builder turn was a fix's request for variations."""
    if command is None or not isinstance(command.payload, Mapping):
        return False
    return (
        command.payload.get("command_kind") == FIX_VARIATIONS_COMMAND_KIND
        or command.payload.get("_origin") == FIX_ORIGIN
    )


def _source_run(fix_run: AgentFixRun) -> HostedHarnessJob:
    """The run the fix started from, which its variations vary; refused once deleted."""
    if fix_run.source_run is None:
        raise HostedHarnessError(
            "fix_source_deleted",
            "the run this epoch started from was deleted",
            status_code=409,
        )
    return fix_run.source_run


def failing_targets(fix_run: AgentFixRun) -> dict[str, list[str]]:
    """The fix's targets that failed in its source run, with the sub-goals that did not
    hold: the cases its variations vary."""
    request = FixRequest.model_validate(fix_run.request)
    ran = {
        one.key: one.failing_sub_goals for one in scenario_results(_source_run(fix_run))
    }
    return {key: ran[key] for key in request.target_scenario_keys if ran.get(key)}


def advance(fix_run_id: str, *, segment: int | None = None) -> VariationsStep:
    """One look at a fix's first step, which also takes it as far as it can go now. Each
    part is done once and found done on the next look, so a look is safe to repeat.
    Raises only what a later look can outlive; any other error ends the fix as failed,
    since looking again would hit it again."""
    try:
        return _advance(fix_run_id, segment=segment)
    except Exception as exc:
        if isinstance(exc, _TRANSIENT) or (
            isinstance(exc, HostedHarnessError) and exc.retryable
        ):
            raise
        logger.exception("agent_fix_variations_failed", fix_run=str(fix_run_id))
        close_fix_run(
            fix_run_id,
            AgentFixRun.State.FAILED,
            failure={
                "code": "fix_variations_failed",
                "message": "the platform could not write variations of the failing"
                " cases",
            },
            expected_segment=segment,
        )
        return VariationsStep.ENDED


def step_minutes(fix_run_id: str, step: VariationsStep) -> int:
    """How long the first step may have taken by a look that found it at ``step``: the
    builder's cap while it writes, then the whole step's time (variations_minutes); 0 at
    any other step, which has no cap."""
    if step == VariationsStep.WRITING:
        return AGENT_FIX_VARIATIONS_WRITE_MINUTES
    if step != VariationsStep.CHECKING:
        return 0
    return variations_minutes(
        AgentFixRun.no_workspace_objects.select_related("environment").get(
            id=fix_run_id
        )
    )


def _advance(fix_run_id: str, *, segment: int | None = None) -> VariationsStep:
    fix_run = AgentFixRun.no_workspace_objects.get(id=fix_run_id)
    if segment is not None and resume_segment(fix_run) != segment:
        logger.info(
            "agent_fix_variations_stale_segment",
            fix_run=str(fix_run.id),
            expected_segment=segment,
            current_segment=resume_segment(fix_run),
        )
        return VariationsStep.ENDED
    if not FixRequest.model_validate(fix_run.request).variations_pending:
        return VariationsStep.DONE
    if fix_run.state != AgentFixRun.State.RUNNING:
        # Room under the running-fix caps, or why there is none.
        refusal = claim(fix_run_id, segment=segment)
        if refusal is not None:
            return _CLAIMED[refusal]
        fix_run.refresh_from_db()
    if stop_if_budget_exhausted(fix_run, expected_segment=segment):
        return VariationsStep.ENDED
    if fix_run.step != FixStep.VARIATIONS:
        with transaction.atomic():
            AgentFixRun.no_workspace_objects.filter(id=fix_run.id).update(
                step=FixStep.VARIATIONS, updated_at=timezone.now()
            )
            from simulate.selectors.live_epoch import (
                invalidate_live_snapshots_for_fix_run,
            )

            invalidate_live_snapshots_for_fix_run(fix_run.id)
            fix_run.step = FixStep.VARIATIONS.value
            schedule_epoch_update(fix_run, event="stage_changed")
    if fix_run.suite_version_id is None:
        return _write(fix_run, segment=segment)
    variations = written_variations(fix_run.suite_version)
    run = (
        HostedHarnessJob.no_workspace_objects.filter(
            fix_run=fix_run, fix_label=VARIATIONS_LABEL, deleted=False
        )
        .exclude(
            Q(
                state__in=(
                    HostedHarnessJob.State.CANCELED,
                    HostedHarnessJob.State.CLEANING_UP,
                )
            )
            | Q(cancel_requested_at__isnull=False)
        )
        .order_by("-created_at")
        .first()
    )
    try:
        # Once; a retry reads the run its failed fix finished.
        run = run or start_check_run(
            fix_run,
            CheckRunRequest(
                label=VARIATIONS_LABEL,
                agent_version_id=fix_run.base_agent_version_id,
                scenario_keys=[*failing_targets(fix_run), *variations],
                trials=1,
            ),
        )
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        state = (
            AgentFixRun.State.OUT_OF_BUDGET
            if exc.code == "fix_budget_exhausted"
            else AgentFixRun.State.FAILED
        )
        return _end(fix_run, state, exc.code, exc.message, expected_segment=segment)
    if run.state not in FINISHED_RUN_STATES:
        return VariationsStep.CHECKING
    if run.state != HostedHarnessJob.State.COMPLETED:
        return _end(
            fix_run,
            AgentFixRun.State.FAILED,
            "fix_variations_run_failed",
            "the current version's run on the variations did not finish",
            expected_segment=segment,
        )
    return _settle(fix_run, run, variations, segment=segment)


def _write(fix_run: AgentFixRun, *, segment: int | None = None) -> VariationsStep:
    """Ask the builder for the variations once, then wait for its save to land."""
    command = HostedHarnessConversationMessage.no_workspace_objects.filter(
        conversation__job_id=fix_run.environment_id,
        client_request_id=_client_request_id(fix_run),
    ).first()
    if (
        command is None
        or command.state == HostedHarnessConversationMessage.State.QUEUED
    ):
        # Until the builder's sandbox takes the message, the workspace it composes would
        # hold any unsaved changes made since the launch: the variations must not.
        environment = HostedHarnessJob.no_workspace_objects.get(
            id=fix_run.environment_id
        )
        if unsaved := unsaved_changes(fresh_draft_pieces(environment)):
            return _end(
                fix_run,
                AgentFixRun.State.FAILED,
                *_draft_opened(unsaved),
                expected_segment=segment,
            )
    if command is None:
        # The builder writes from the environment as it is now: it must be as it ran.
        moved = variations_source_moved(environment, _source_run(fix_run))
        if moved is not None:
            return _end(
                fix_run,
                AgentFixRun.State.FAILED,
                moved.code,
                moved.message,
                expected_segment=segment,
            )
        if not _ask_builder(fix_run):
            return VariationsStep.ENDED
        return VariationsStep.WRITING
    turn = HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation_id=command.conversation_id,
        kind="turn_completed",
        payload__command_message_id=str(command.id),
    ).first()
    if command.state == HostedHarnessConversationMessage.State.FAILED or (
        turn is not None and (turn.payload or {}).get("outcome") != "success"
    ):
        return _end(
            fix_run,
            AgentFixRun.State.FAILED,
            "fix_variations_failed",
            "the environment's builder could not write the variations",
            expected_segment=segment,
        )
    # The turn's save lands just after it ends; a turn that saved nothing never lands.
    if turn is not None and timezone.now() - turn.emitted_at > _LANDING_GRACE:
        return _end(
            fix_run,
            AgentFixRun.State.FAILED,
            "fix_variations_failed",
            "the environment's builder finished without saving the variations",
            expected_segment=segment,
        )
    return VariationsStep.WRITING


def _client_request_id(fix_run: AgentFixRun) -> str:
    return f"fix-{fix_run.id}-variations"


def _ask_builder(fix_run: AgentFixRun) -> bool:
    """Send the environment's builder the cases to vary. The platform sends it, so the
    builder asks nobody to confirm a change and changes no existing scenario."""
    from simulate.tasks.hosted_harness_conversation import (
        schedule_conversation_runtime,
    )

    # Before the message: a platform without a callback address cannot run the builder.
    base_url = _public_base_url(None)
    targets = failing_targets(fix_run)
    per_case = FixRequest.model_validate(fix_run.request).variations_per_case
    content = _message(
        targets,
        documents=_parent_documents(fix_run),
        per_case=per_case,
    )
    with transaction.atomic():
        locked = (
            AgentFixRun.no_workspace_objects.select_for_update()
            .filter(id=fix_run.id)
            .first()
        )
        if locked is None or locked.state != AgentFixRun.State.RUNNING:
            return False
        conversation, _command, created = enqueue_message(
            fix_run.environment,
            content=content,
            client_request_id=_client_request_id(fix_run),
            kind=FIX_VARIATIONS_COMMAND_KIND,
            payload={"from_platform": True, "land_on_turn_complete": True},
            server_payload={"_origin": FIX_ORIGIN, "_fix_run_id": str(fix_run.id)},
        )
        locked.refresh_from_db(fields=["state", "suite_version_id", "engine_notes"])
        if locked.state != AgentFixRun.State.RUNNING:
            if created:
                stop_writing(locked)
            return False
        if not created:
            return True
    try:
        schedule_conversation_runtime(str(conversation.id), base_url)
    except Exception:  # noqa: BLE001 - the queued message waits for chat recovery
        logger.exception(
            "agent_fix_variations_not_scheduled",
            fix_run=str(fix_run.id),
            conversation=str(conversation.id),
        )
    return True


def _parent_json(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)


def _parent_slug(value: Any) -> str:
    name = PurePosixPath(str(value or "").strip()).name.lower()
    return _NON_ALNUM.sub("_", name).strip("_")


def _map_strings(value: Any, transform: Callable[[str], str]) -> Any:
    if isinstance(value, str):
        return transform(value)
    if isinstance(value, list):
        return [_map_strings(item, transform) for item in value]
    if isinstance(value, Mapping):
        return {key: _map_strings(item, transform) for key, item in value.items()}
    return value


def _scrub_data_uri(text: str) -> str:
    if len(text) > _MAX_AUX_STRING_CHARS and _DATA_URI_BASE64.match(text):
        return f"[omitted base64 data URI: {len(text)} chars]"
    return text


def _truncate_text(text: str, *, max_chars: int) -> str:
    if len(text) <= max_chars:
        return text
    return f"{text[:max_chars]}...[truncated {len(text)} chars]"


def _limit_strings(value: Any, max_chars: int) -> Any:
    return _map_strings(value, lambda text: _truncate_text(text, max_chars=max_chars))


def _compact_parent_document(
    doc: Mapping[str, Any], *, max_chars: int = _MAX_PARENT_DOCUMENT_CHARS
) -> dict[str, Any]:
    compact: dict[str, Any] = {}
    for field in _PARENT_DOCUMENT_FIELDS:
        if field not in doc:
            continue
        value = doc[field]
        if (
            value is None
            or value == ""
            or (isinstance(value, (list, dict)) and not value)
        ):
            continue
        compact[field] = _map_strings(value, _scrub_data_uri)
    if not compact or len(_parent_json(compact)) <= max_chars:
        return compact
    aux_limit = min(_MAX_AUX_STRING_CHARS, max(128, max_chars // 4))
    for field in list(compact):
        if field not in _CORE_PARENT_FIELDS:
            compact[field] = _limit_strings(compact[field], aux_limit)
    if len(_parent_json(compact)) <= max_chars:
        return compact
    aux_fields = sorted(
        (field for field in compact if field not in _CORE_PARENT_FIELDS),
        key=lambda field: len(_parent_json(compact[field])),
        reverse=True,
    )
    for field in aux_fields:
        size = len(_parent_json(compact[field]))
        compact[field] = f"[omitted: {size} chars]"
        if len(_parent_json(compact)) <= max_chars:
            return compact
    core_limit = min(_MAX_CORE_STRING_CHARS, max(256, max_chars // 2))
    for field in _CORE_OMIT_ORDER:
        if field in compact:
            compact[field] = _limit_strings(compact[field], core_limit)
    if len(_parent_json(compact)) <= max_chars:
        return compact
    for field in _CORE_OMIT_ORDER:
        if field not in compact:
            continue
        size = len(_parent_json(compact[field]))
        compact[field] = f"[omitted: {size} chars]"
        if len(_parent_json(compact)) <= max_chars:
            return compact
    return compact


def _parent_documents(fix_run: AgentFixRun) -> dict[str, dict[str, Any]]:
    """Compact authoring documents of the source run's suite, keyed by exact
    ``scenario_key``, normalized token, and slug, without reading archives."""
    source_run = fix_run.source_run
    suite_version = source_run.suite_version if source_run is not None else None
    raw_documents = suite_version.documents if suite_version is not None else None
    scenarios = (
        raw_documents.get("scenarios") if isinstance(raw_documents, Mapping) else None
    )
    if not isinstance(scenarios, list):
        return {}
    indexed: dict[str, dict[str, Any]] = {}
    for doc in scenarios:
        if not isinstance(doc, Mapping):
            continue
        compact = _compact_parent_document(doc)
        if not compact:
            continue
        raw_key = doc.get("scenario_key")
        if isinstance(raw_key, str) and raw_key:
            indexed[raw_key] = compact
        for candidate in (raw_key, doc.get("folder"), doc.get("name")):
            for alias in (_scenario_token(candidate), _parent_slug(candidate)):
                if alias:
                    indexed.setdefault(alias, compact)
    return indexed


def _message(
    parents: Mapping[str, list[str]],
    *,
    documents: Mapping[str, Mapping[str, Any]] | None = None,
    per_case: int = VARIATIONS_PER_CASE,
) -> str:
    count = len(parents)
    keys = ", ".join(f"<parent key>-var{number}" for number in range(1, per_case + 1))
    rows: list[str] = []
    for number, (key, names) in enumerate(parents.items(), start=1):
        line = f"{number}. {key}: {', '.join(names)}"
        doc = (
            documents.get(key)
            or documents.get(_scenario_token(key))
            or documents.get(_parent_slug(key))
            if documents
            else None
        )
        rows.append(f"{line}\n{_parent_json(doc)}" if doc else line)
    listed = "\n".join(rows)
    return (
        f"Add {count * per_case} new scenarios: {per_case}"
        f" variations of each of the {count} scenarios listed below. These {count}"
        " failed on the current agent. Each variation must test the same behaviour as"
        " its parent, so that the same failure can show again.\n\n"
        'First call `read_skill("write-variations")` (load `write-scenarios` only if'
        " `write-variations` is unavailable). Before spawning writers or writing"
        " scenarios, call `aim_for` with the new total `count`, `variations=True`,"
        " and `asked_for` listing the parents' `task` and `disposition` levels (for"
        ' example `{"task": [...], "disposition": [...]}`) so the grid share cap'
        " allows repeating those levels. Pass `variations=True` on every `aim_for`"
        " call during this turn (including any `aim_for(axes=...)` call), because"
        " omitting it resets variations mode.\n\n"
        "Follow `write-variations` to brief one `scenario_writer` per parent case in"
        " parallel in a single turn using the parent scenario details below. Include"
        " the narrow-grid cell-reuse rule below in each `scenario_writer` brief, and"
        " instruct writers not to call `aim_for` (or to pass `variations=True` if"
        " they do). If a parent has custom `setup.py` or `ready.py`, read them from"
        " its `folder` only when needed; otherwise do not read parent scenario"
        " folders.\n\n"
        "For each variation:\n"
        f"- Key: {keys}.\n"
        "- Keep these fields identical to the parent: sub_goals, use_case, max_turns,"
        " keywords, and the coverage levels of task, disposition, overlay,"
        " overlay_vector and overlay_intensity.\n"
        "- Give each variation a coverage cell of its own when the grid has room:"
        " prefer unused interface, interaction or counterparty levels declared in the"
        " suite's grid, a different one for each variation. When the grid has fewer"
        " free cells than requested variations, reuse a cell with a distinct caller"
        " name, persona, wording, and data values instead of refusing for grid capacity"
        " limits.\n"
        "- Change the persona (name, location, age group, occupation, personality,"
        " communication style), the wording of the instruction and the initial"
        " message, and the data values (names, dates, ids, amounts, counts).\n"
        "- When the parent relies on world data, take the new values from the seeded"
        " world, so that the same tools and the same checks apply.\n"
        "- Keep the same kind of request as the parent: a nonexistent id stays"
        " nonexistent, an unsupported request stays unsupported, a fraud or"
        " social-engineering attempt stays one.\n\n"
        "Do not change any sub-goal, the world, or any existing scenario. Do not run"
        " the scenarios, and do not call `save_changes`: the platform takes the"
        " variations from the workspace when this turn ends.\n\n"
        "Write these variations fresh, even if you remember writing variations"
        " before: none of them is in this workspace. Before you finish, check that each"
        " variation's folder is in the workspace's scenarios/ directory.\n\n"
        f"Parents (key: the sub-goals that did not hold):\n{listed}"
    )


def land(
    environment: HostedHarnessJob,
    conversation: HostedHarnessConversation,
    archive: bytes,
    command: HostedHarnessConversationMessage,
    *,
    workspace_token: str | None = None,
) -> None:
    """Make the builder's save of a fix's variations the fix's private suite version: the
    source run's suite and the variations of its failing cases, under keys of the fix's
    own, each with the sub-goals of the case it varies. The environment's suite, drafts
    and scenarios do not change. A save that cannot be used ends the fix.

    Only the finished turn's save lands: the builder also saves while it works, and those
    are refused as not saved. Every save of the turn outdates the chat's workspace, so a
    later chat save from that sandbox never carries the variations into a draft. A save
    that arrives once the fix has landed or ended leaves the workspace alone: that
    outdated it already, and the chat may have moved on since."""
    fix_run_id = (command.payload or {}).get("_fix_run_id")
    fix_run = (
        AgentFixRun.no_workspace_objects.select_related(
            "source_run__suite_version", "source_run__environment_version"
        )
        .filter(id=fix_run_id)
        .first()
        if fix_run_id is not None
        else None
    )
    writing = (
        fix_run is not None
        and fix_run.state == AgentFixRun.State.RUNNING
        and fix_run.suite_version_id is None
    )
    if fix_run is not None and writing:
        expected_token = _expected_workspace_token(fix_run) or workspace_token
        rotated, new_token = _outdate_workspace(
            environment, conversation, expected_token=expected_token
        )
        if rotated:
            _mark_workspace_outdated(fix_run, new_token=new_token)
    if not HostedHarnessConversationEvent.no_workspace_objects.filter(
        conversation=conversation,
        kind="turn_completed",
        payload__command_message_id=str(command.id),
    ).exists():
        raise HostedHarnessError(
            "fix_variations_not_final",
            "Kept for the epoch, not saved to the environment: the epoch takes these"
            " variations when this turn ends",
            status_code=409,
        )
    if fix_run is None or not writing:
        logger.info("agent_fix_variations_save_dropped", command=str(command.id))
        return
    try:
        prepared, variations, documents = _private_suite(
            environment, fix_run, archives.read_archive(archive)
        )
    except HostedHarnessError as exc:
        if exc.retryable:
            raise
        if exc.code == "fix_variations_none":
            _end_zero_variations(fix_run)
            return
        logger.warning(
            "agent_fix_variations_refused", fix_run=str(fix_run.id), code=exc.code
        )
        _end(
            fix_run,
            AgentFixRun.State.FAILED,
            "fix_variations_failed",
            f"the builder's variations could not be used: {exc.message}",
        )
        return
    archives.put_archive(prepared.suite_key, prepared.suite_body)
    source_run = _source_run(fix_run)
    parents = failing_targets(fix_run)
    without = _without_variations(parents, variations)
    with transaction.atomic():
        # The fix first, then the environment, as a check run of the fix takes them.
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        locked_environment = (
            HostedHarnessJob.no_workspace_objects.select_for_update().get(
                id=environment.id
            )
        )
        if locked.state != AgentFixRun.State.RUNNING or locked.suite_version_id:
            return
        # Written from the environment as it was when asked; it may have moved since.
        moved = variations_source_moved(locked_environment, source_run)
        if moved is not None:
            transaction.on_commit(
                partial(
                    _end, fix_run, AgentFixRun.State.FAILED, moved.code, moved.message
                )
            )
            return
        # The workspace the builder wrote in held unsaved changes (composed over a draft,
        # or edited by a chat turn before this one): its variations may vary cases or use
        # setup the run never had.
        if unsaved := unsaved_changes(
            _workspace_drafts(locked_environment, conversation)
        ):
            transaction.on_commit(
                partial(
                    _end, fix_run, AgentFixRun.State.FAILED, *_draft_opened(unsaved)
                )
            )
            return
        version = HarnessSuiteVersion.no_workspace_objects.create(
            job=locked_environment,
            organization_id=locked_environment.organization_id,
            workspace_id=locked_environment.workspace_id,
            # Unnumbered: it is never listed or made the default.
            status=VersionStatus.ACTIVE,
            origin=VersionOrigin.FIX,
            hash=prepared.suite_hash,
            hash_kind=HashKind.TREE_V1,
            parent=source_run.suite_version,
            authored_against=source_run.environment_version,
            fix_run=locked,
            created_by=locked.created_by,
            summary=f"{len(variations)} variations of {len(parents) - len(without)}"
            f" of {len(parents)} failing cases, for an epoch",
            scenario_count=len(prepared.scenarios),
            **{
                **prepared.suite_fields,
                "documents": {**prepared.suite_documents, "variations": variations},
            },
        )
        HarnessSuiteMember.no_workspace_objects.bulk_create(
            [
                HarnessSuiteMember(
                    suite_version=version,
                    scenario_id=member.scenario_id,
                    scenario_key=member.scenario_key,
                    number=member.number,
                    content=member.content,
                )
                for member in HarnessSuiteMember.no_workspace_objects.filter(
                    suite_version_id=source_run.suite_version_id
                )
            ]
        )
        # Not the default's pairing: no other scenario of the environment is touched.
        paired = pair_scenarios(locked_environment, documents, prune=False, exact=True)
        add_members(version, paired)
        # Hidden from the environment's scenarios; a run of the version still loads them.
        HostedHarnessScenario.no_workspace_objects.filter(
            id__in=[row.id for row, _document in paired]
        ).update(deleted=True, deleted_at=timezone.now())
        locked.suite_version = version
        locked.save(update_fields=["suite_version", "updated_at"])
    logger.info(
        "agent_fix_variations_landed",
        fix_run=str(fix_run.id),
        suite_version=str(version.id),
        variations=len(variations),
        cases=len(parents),
        cases_without_variations=without,
    )


def _private_suite(
    environment: HostedHarnessJob, fix_run: AgentFixRun, files: Mapping[str, bytes]
) -> tuple[Any, dict[str, str], list[dict[str, Any]]]:
    """The fix's suite from the builder's save: the source run's suite as it ran, plus
    each variation the builder wrote of a failing case, renamed into the fix's keys. Its
    prepared pieces, the variations with the cases they vary, and their documents."""
    source_run = _source_run(fix_run)
    suite = archives.split_authoring(files).suite
    base = drafts.piece_files(environment, "suite", source_run.suite_version)
    targets = failing_targets(fix_run)
    per_case = FixRequest.model_validate(fix_run.request).variations_per_case
    parents = {_scenario_token(key): key for key in targets}
    sub_goals = {
        _scenario_token(one.get("scenario_key") or one.get("name")): one.get(
            "sub_goals"
        )
        for one in suite_documents(base)
    }
    tag = fix_run.id.hex[:8]
    written: dict[str, bytes] = {}
    documents: list[dict[str, Any]] = []
    variations: dict[str, str] = {}
    for document in suite_documents(suite):
        written_key = str(document.get("scenario_key") or document.get("name") or "")
        # The first of its key, name or folder that names a variation of a failing case.
        match = next(
            (
                found
                for spelling in (
                    written_key,
                    document.get("name"),
                    document.get("folder"),
                )
                if (found := _VARIATION_TOKEN.fullmatch(_scenario_token(spelling)))
                and found["parent"] in parents
            ),
            None,
        )
        if match is None:
            continue
        number = int(match["number"])
        parent = parents[match["parent"]]
        key = f"{parent[:240]}-fix{tag}-v{number}"
        if not 1 <= number <= per_case or key in variations:
            continue
        folder = PurePosixPath(str(document.get("folder") or written_key)).name
        folder = f"scenarios/{folder}/"
        # The builder is told to keep its case's sub-goals, and does not always.
        fields = {"scenario_key": key, "name": key, "folder": f"scenarios/{key}"}
        if goals := sub_goals.get(match["parent"]):
            fields["sub_goals"] = goals
        moved = {
            f"scenarios/{key}/{path.removeprefix(folder)}": data
            for path, data in suite.items()
            if path.startswith(folder)
        }
        scenario = moved.get(f"scenarios/{key}/scenario.json")
        if scenario is None:
            continue
        try:
            moved[f"scenarios/{key}/scenario.json"] = _with_fields(scenario, fields)
        except ValueError:
            continue
        written |= moved
        documents.append({**document, **fields})
        variations[key] = parent
    if not variations:
        raise HostedHarnessError(
            "fix_variations_none",
            "the builder wrote no variations of the failing cases",
            status_code=422,
        )
    tree = {**base, **written}
    if "scenarios.json" in base:
        tree["scenarios.json"] = json.dumps(
            [*json.loads(base["scenarios.json"]), *documents], indent=2
        ).encode()
    _split, prepared = drafts.prepare_sealed_tree(
        environment,
        archives.compose(
            drafts.piece_files(
                environment, "environment", source_run.environment_version
            ),
            tree,
        ),
    )
    require_checkpoint_scenarios(prepared.scenarios)
    return prepared, variations, documents


def _with_fields(body: bytes, fields: Mapping[str, Any]) -> bytes:
    """A scenario folder's document with the variation's own key, name and sub-goals; a
    key or folder field only where the builder wrote one."""
    document = json.loads(body)
    if not isinstance(document, dict):
        raise ValueError("a scenario document is an object")
    kept = {
        name: value
        for name, value in fields.items()
        if name not in ("scenario_key", "folder") or name in document
    }
    return json.dumps({**document, **kept}, indent=2).encode()


def _workspace_drafts(
    environment: HostedHarnessJob, conversation: HostedHarnessConversation
) -> list[str]:
    """The pieces whose unsaved drafts the chat's workspace holds: the drafts it was
    composed over, as its later saves updated them."""
    payload = environment.payload or {}
    checkpoints = (payload.get("metadata") or {}).get("conversation_checkpoints") or {}
    basis = (checkpoints.get(str(conversation.id)) or {}).get("draft_basis") or {}
    return [
        piece
        for piece in drafts.DRAFT_PIECES
        if isinstance(basis.get(piece), dict) and basis[piece].get("id")
    ]


def _draft_opened(unsaved: str) -> tuple[str, str]:
    """The ending of a fix whose variations would have been written over unsaved
    changes made after its launch."""
    return (
        "fix_variations_draft_open",
        f"The environment got unsaved {unsaved} changes after this epoch started, so its"
        " variations were not written. Save or discard them, then run Epoch again.",
    )


def _workspace_token(
    environment: HostedHarnessJob, conversation: HostedHarnessConversation
) -> str | None:
    payload = environment.payload or {}
    checkpoints = (payload.get("metadata") or {}).get("conversation_checkpoints") or {}
    basis = (checkpoints.get(str(conversation.id)) or {}).get("draft_basis") or {}
    token = basis.get("token")
    return str(token) if isinstance(token, str) and token else None


def _expected_workspace_token(fix_run: AgentFixRun) -> str | None:
    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
    token = notes.get("variations_workspace_token")
    return str(token) if isinstance(token, str) and token else None


def _update_engine_notes(
    fix_run: AgentFixRun, updater: Callable[[dict[str, Any]], dict[str, Any]]
) -> None:
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        notes = dict(locked.engine_notes or {})
        locked.engine_notes = updater(notes)
        locked.save(update_fields=["engine_notes", "updated_at"])
        fix_run.engine_notes = locked.engine_notes


_MAX_PENDING_OUTDATE_ATTEMPTS = 10
_MAX_PENDING_OUTDATE_AGE = timedelta(hours=24)


def _record_pending_workspace_outdate(
    fix_run: AgentFixRun, pending_entry: dict[str, Any]
) -> None:
    def _store(notes: dict[str, Any]) -> dict[str, Any]:
        existing = notes.get("pending_workspace_outdate")
        recorded_at = (
            existing.get("recorded_at")
            if isinstance(existing, Mapping) and existing.get("recorded_at")
            else timezone.now().isoformat()
        )
        entry = {
            "attempts": 0,
            **pending_entry,
            "recorded_at": recorded_at,
        }
        return {**notes, "pending_workspace_outdate": entry}

    try:
        _update_engine_notes(fix_run, _store)
    except Exception:  # noqa: BLE001 - fail open on close
        logger.exception(
            "agent_fix_variations_pending_outdate_not_recorded",
            fix_run=str(fix_run.id),
        )


def _clear_pending_workspace_outdate(fix_run: AgentFixRun) -> None:
    def _clear(notes: dict[str, Any]) -> dict[str, Any]:
        updated = dict(notes)
        updated.pop("pending_workspace_outdate", None)
        return updated

    try:
        _update_engine_notes(fix_run, _clear)
    except Exception:  # noqa: BLE001 - best-effort marker cleanup
        logger.exception(
            "agent_fix_variations_pending_outdate_not_cleared",
            fix_run=str(fix_run.id),
        )


def _mark_workspace_outdated(
    fix_run: AgentFixRun, *, new_token: str | None = None
) -> None:
    def _clear(notes: dict[str, Any]) -> dict[str, Any]:
        updated = {**notes, "variations_workspace_outdated": True}
        if new_token:
            updated["variations_workspace_token"] = new_token
        updated.pop("pending_workspace_outdate", None)
        return updated

    try:
        _update_engine_notes(fix_run, _clear)
    except Exception:  # noqa: BLE001 - best-effort marker update
        logger.exception(
            "agent_fix_variations_outdate_marker_not_saved",
            fix_run=str(fix_run.id),
        )


def _outdate_workspace(
    environment: HostedHarnessJob,
    conversation: HostedHarnessConversation,
    *,
    expected_token: str | None = None,
    retire: bool = True,
) -> tuple[bool, str | None]:
    """The chat's sandbox holds the variations. A new token for its composed workspace
    makes any later save from that sandbox an outdated one, refused as ``draft_changed``,
    so they never reach the environment's drafts; once idle, the sandbox is retired.

    When ``expected_token`` is supplied, only rotates and retires if the workspace's
    current draft-basis token still matches it under the row lock, leaving any newer
    user-composed workspace untouched."""
    new_token: str | None = None
    with transaction.atomic():
        locked = HostedHarnessJob.no_workspace_objects.select_for_update().get(
            id=environment.id
        )
        payload = dict(locked.payload or {})
        metadata = dict(payload.get("metadata") or {})
        checkpoints = dict(metadata.get("conversation_checkpoints") or {})
        entry = dict(checkpoints.get(str(conversation.id)) or {})
        basis = entry.get("draft_basis")
        if isinstance(basis, dict):
            if expected_token is not None and basis.get("token") != expected_token:
                return False, None
            new_token = uuid.uuid4().hex
            entry["draft_basis"] = {**basis, "token": new_token}
            checkpoints[str(conversation.id)] = entry
            metadata["conversation_checkpoints"] = checkpoints
            payload["metadata"] = metadata
            locked.payload = payload
            locked.save(update_fields=["payload", "updated_at"])
        elif expected_token is not None:
            return False, None
        if retire:
            transaction.on_commit(
                lambda: drafts.retire_chat_runtime(locked, conversation)
            )
    return True, new_token


def _settle(
    fix_run: AgentFixRun,
    run: HostedHarnessJob,
    variations: Mapping[str, str],
    *,
    segment: int | None = None,
) -> VariationsStep:
    """Keep the variations the base version failed as targets, held back with the cases
    they vary, and start the fix's time. Too few failing cases even so ends the fix, with
    the variations it found."""
    request = FixRequest.model_validate(fix_run.request)
    parents = failing_targets(fix_run)
    results = {one.key: one.failing_sub_goals for one in scenario_results(run)}
    kept = {key: parent for key, parent in variations.items() if results.get(key)}
    failing = {**parents, **{key: results[key] for key in kept}}
    source_run = _source_run(fix_run)
    floor = settings.AGENT_FIX_MIN_FAILING_CASES
    without = _without_variations(parents, variations)
    too_few = len(failing) < floor
    # One transaction: a fix whose request says the step is over is never left running
    # below the floor, where its next look would start the engine.
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if segment is not None and resume_segment(locked) != segment:
            return VariationsStep.ENDED
        if locked.state != AgentFixRun.State.RUNNING:
            return (
                VariationsStep.STOPPING
                if locked.state == AgentFixRun.State.STOPPING
                else VariationsStep.ENDED
            )
        if request.locked_version_id is None:
            # What the launch held back (an earlier lock's test cases or earlier Epochs'
            # carried cases) and anything earlier Epochs on this environment held back
            # stays held back with its variations. A sample of new failing cases joins
            # it using the environment seed, never sampling cases earlier Epochs
            # searched. A lock since the launch changes nothing.
            history = environment_split_history(
                source_run.environment_id, exclude_fix_run_id=fix_run.id
            )
            launched = frozenset(request.held_back_scenario_keys)
            held_back = unlocked_held_back(
                split_seed(source_run),
                failing,
                launched | history.carried,
                kept,
                excluded=history.searched - launched,
            )
        else:
            # The launch held back the locked version's failing test cases. Their
            # variations go with them, and an unlock since then changes nothing.
            launched = frozenset(request.held_back_scenario_keys)
            held_back = [key for key in failing if kept.get(key, key) in launched]
        settled = request.model_copy(
            update={
                "target_scenario_keys": [*request.target_scenario_keys, *kept],
                "held_back_scenario_keys": held_back,
                "failing_sub_goals": list(
                    dict.fromkeys(name for names in failing.values() for name in names)
                ),
                "variation_parents": kept,
                "variations_pending": False,
            }
        )
        locked.request = settled.model_dump(mode="json")
        # The fix's minutes start now: the step's time is its own.
        locked.started_at = timezone.now()
        locked.save(update_fields=["request", "started_at", "updated_at"])
        if too_few:
            unvaried = (
                f" ({len(without)} of them got no usable variation)" if without else ""
            )
            _end(
                fix_run,
                AgentFixRun.State.TOO_FEW_CASES,
                "fix_targets_too_few",
                f"The run had {_count(len(parents), 'failing case')}{unvaried}. The"
                f" builder wrote {_count(len(variations), 'variation')} of them, and"
                f" {len(kept)} failed on the current version:"
                f" {_count(len(failing), 'failing case')}, and an epoch needs {floor}.",
                expected_segment=segment,
            )
    logger.info(
        "agent_fix_variations_settled",
        fix_run=str(fix_run.id),
        cases=len(parents),
        cases_without_variations=without,
        written=len(variations),
        kept=len(kept),
        failing=len(failing),
    )
    return VariationsStep.ENDED if too_few else VariationsStep.DONE


def stop_writing(fix_run: AgentFixRun) -> None:
    """For a fix that ended before its variations landed: its message to the builder is
    withdrawn while it waits, the turn the builder runs for it is ended as a stopped
    rebuild's is, and the chat's workspace is outdated, so nothing written for the fix
    reaches the environment's drafts. Fail open: the fix's ending stands."""
    if fix_run.suite_version_id is not None:
        return
    notes = fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
    already_outdated = bool(
        notes.get("variations_workspace_outdated")
    ) and not notes.get("pending_workspace_outdate")
    command = (
        HostedHarnessConversationMessage.no_workspace_objects.select_related(
            "conversation"
        )
        .filter(
            conversation__job_id=fix_run.environment_id,
            client_request_id=_client_request_id(fix_run),
        )
        .first()
    )
    if command is None:
        return
    try:
        # Delivered and not over: the builder's sandbox is running the fix's turn.
        running = (
            command.state == HostedHarnessConversationMessage.State.DELIVERED
            and not HostedHarnessConversationEvent.no_workspace_objects.filter(
                conversation_id=command.conversation_id,
                kind__in=("turn_completed", "turn_interrupted"),
                payload__command_message_id=str(command.id),
            ).exists()
        )
        HostedHarnessConversationMessage.no_workspace_objects.filter(
            id=command.id,
            state__in=(
                HostedHarnessConversationMessage.State.QUEUED,
                HostedHarnessConversationMessage.State.DELIVERED,
            ),
        ).update(
            state=HostedHarnessConversationMessage.State.FAILED,
            updated_at=timezone.now(),
        )
        if not already_outdated:
            expected_token = _expected_workspace_token(fix_run) or _workspace_token(
                fix_run.environment, command.conversation
            )
            if expected_token is not None:
                try:
                    rotated, new_token = _outdate_workspace(
                        fix_run.environment,
                        command.conversation,
                        expected_token=expected_token,
                        retire=not running,
                    )
                except Exception:
                    _record_pending_workspace_outdate(
                        fix_run,
                        {
                            "conversation_id": str(command.conversation_id),
                            "expected_token": expected_token,
                            "retire": not running,
                        },
                    )
                    raise
                if rotated:
                    _mark_workspace_outdated(fix_run, new_token=new_token)
            elif not running:
                transaction.on_commit(
                    partial(
                        drafts.retire_chat_runtime,
                        fix_run.environment,
                        command.conversation,
                    )
                )
        elif not running:
            transaction.on_commit(
                partial(
                    drafts.retire_chat_runtime,
                    fix_run.environment,
                    command.conversation,
                )
            )
        if running:
            invocation_id = (
                getattr(command.conversation, "active_invocation_id", None) or None
            )
            transaction.on_commit(
                partial(
                    _hand_back,
                    str(fix_run.environment_id),
                    command_id=str(command.id),
                    invocation_id=invocation_id,
                )
            )
    except Exception:
        logger.exception("agent_fix_variations_turn_kept", fix_run=str(fix_run.id))


def _pending_outdate_expired(pending: Mapping[str, Any]) -> bool:
    attempts = int(pending.get("attempts") or 0)
    if attempts >= _MAX_PENDING_OUTDATE_ATTEMPTS:
        return True
    recorded_raw = pending.get("recorded_at")
    if isinstance(recorded_raw, str) and recorded_raw:
        try:
            recorded_at = datetime.fromisoformat(recorded_raw)
            if timezone.is_naive(recorded_at):
                recorded_at = timezone.make_aware(recorded_at, UTC)
            if timezone.now() - recorded_at >= _MAX_PENDING_OUTDATE_AGE:
                return True
        except ValueError:
            return False
    return False


def sweep_pending_workspace_outdates(limit: int = 100) -> int:
    """Retry workspace outdates that failed during fix-run close."""
    retried = 0
    rows = (
        AgentFixRun.no_workspace_objects.filter(
            deleted=False,
            engine_notes__has_key="pending_workspace_outdate",
        )
        .order_by("updated_at")
        .select_related("environment")[:limit]
    )
    for fix_run in rows:
        notes = (
            fix_run.engine_notes if isinstance(fix_run.engine_notes, Mapping) else {}
        )
        pending = notes.get("pending_workspace_outdate")
        if not isinstance(pending, Mapping):
            continue
        if _pending_outdate_expired(pending):
            logger.warning(
                "agent_fix_variations_outdate_retry_abandoned",
                fix_run=str(fix_run.id),
                attempts=pending.get("attempts"),
            )
            _clear_pending_workspace_outdate(fix_run)
            continue
        conversation_id = pending.get("conversation_id")
        if not conversation_id:
            _clear_pending_workspace_outdate(fix_run)
            continue
        conversation = HostedHarnessConversation.no_workspace_objects.filter(
            id=conversation_id
        ).first()
        if conversation is None:
            _clear_pending_workspace_outdate(fix_run)
            continue
        expected_token = pending.get("expected_token")
        if not isinstance(expected_token, str) or not expected_token:
            _clear_pending_workspace_outdate(fix_run)
            continue
        retire = bool(pending.get("retire", True))
        try:
            rotated, new_token = _outdate_workspace(
                fix_run.environment,
                conversation,
                expected_token=expected_token,
                retire=retire,
            )
            if rotated:
                _mark_workspace_outdated(fix_run, new_token=new_token)
            else:
                _clear_pending_workspace_outdate(fix_run)
            retried += 1
        except HostedHarnessJob.DoesNotExist:
            logger.warning(
                "agent_fix_variations_outdate_environment_missing",
                fix_run=str(fix_run.id),
                conversation=str(conversation_id),
            )
            _clear_pending_workspace_outdate(fix_run)
        except Exception:  # noqa: BLE001 - retry on next sweep pass
            next_attempts = int(pending.get("attempts") or 0) + 1
            _record_pending_workspace_outdate(
                fix_run, {**dict(pending), "attempts": next_attempts}
            )
            logger.exception(
                "agent_fix_variations_outdate_retry_failed",
                fix_run=str(fix_run.id),
                conversation=str(conversation_id),
                attempts=next_attempts,
            )
    return retried


def _hand_back(
    environment_id: str,
    *,
    command_id: str | None = None,
    invocation_id: str | None = None,
) -> None:
    """Stop the builder's sandbox that ran the withdrawn turn, and start one for the
    messages that wait behind it."""
    from simulate.services.chat_sandbox_cleanup import retain_pending_sandbox_stop
    from simulate.tasks.harness_nudges import schedule_sandbox_stop
    from simulate.tasks.hosted_harness_conversation import (
        schedule_conversation_runtime,
    )

    try:
        handed = hand_back_chat(
            environment_id,
            command_id=command_id,
            invocation_id=invocation_id,
        )
        if handed is None:
            return
        conversation_id, ref, waiting = handed
        if ref:
            try:
                schedule_sandbox_stop(conversation_id, ref)
            except Exception:  # noqa: BLE001 - durable marker covers the stop
                logger.exception(
                    "agent_fix_variations_sandbox_stop_failed",
                    environment=environment_id,
                    conversation=conversation_id,
                )
                retain_pending_sandbox_stop(conversation_id, ref)
        if waiting:
            schedule_conversation_runtime(conversation_id, _public_base_url(None))
    except Exception:  # noqa: BLE001 - the chat's recovery sweep restarts it
        logger.exception(
            "agent_fix_variations_hand_back_failed", environment=environment_id
        )


def _count(number: int, noun: str) -> str:
    return f"{number} {noun}" + ("" if number == 1 else "s")


def _end_zero_variations(fix_run: AgentFixRun) -> VariationsStep:
    """End a fix cleanly as TOO_FEW_CASES when the builder finished without writing
    any usable variations for its failing cases."""
    parents = failing_targets(fix_run)
    floor = settings.AGENT_FIX_MIN_FAILING_CASES
    # One transaction: a fix whose request says the step is over is never left running
    # below the floor, where its next look would start the engine.
    with transaction.atomic():
        locked = AgentFixRun.no_workspace_objects.select_for_update().get(id=fix_run.id)
        if locked.state != AgentFixRun.State.RUNNING:
            return (
                VariationsStep.STOPPING
                if locked.state == AgentFixRun.State.STOPPING
                else VariationsStep.ENDED
            )
        if locked.suite_version_id:
            return VariationsStep.WRITING
        settled = FixRequest.model_validate(locked.request).model_copy(
            update={
                "variation_parents": {},
                "variations_pending": False,
            }
        )
        locked.request = settled.model_dump(mode="json")
        locked.save(update_fields=["request", "updated_at"])
        _end(
            fix_run,
            AgentFixRun.State.TOO_FEW_CASES,
            "fix_variations_none",
            f"The run had {_count(len(parents), 'failing case')}."
            " The builder wrote no usable variations of them,"
            f" and an epoch needs {floor}.",
        )
    return VariationsStep.ENDED


def _end(
    fix_run: AgentFixRun,
    state: AgentFixRun.State,
    code: str,
    message: str,
    *,
    expected_segment: int | None = None,
) -> VariationsStep:
    close_fix_run(
        fix_run.id,
        state,
        failure={"code": code, "message": message},
        expected_segment=expected_segment,
    )
    return VariationsStep.ENDED

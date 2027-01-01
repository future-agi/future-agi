"""An environment's held-back cases: what a coding agent may not read, and the counts
it gets back when it verifies an agent version on them.

The set is stored on the environment's payload metadata, beside the default suite
version it was last carried to. A coding agent reads only that suite, without those
cases, cannot run them, and learns how a version did on them only as counts.

The cases are hidden from the API only. A run's sandbox holds every case of its suite,
and the agent under test runs there as the same OS user as the harness, so a hostile
candidate can read them and speak them into a transcript the key reads. The OS-user
split follow-up closes that.
"""

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, cast
from uuid import UUID

from accounts.authentication import is_coding_agent_key
from accounts.models import OrgApiKey
from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    blocked_hosts_from,
    egress_blocked_message,
)
from simulate.held_back_metadata import HELD_BACK_METADATA_KEY as HELD_BACK_METADATA_KEY
from simulate.models import HostedHarnessExecution, HostedHarnessJob
from simulate.models.harness_versioning import HarnessLockedVersion
from simulate.pydantic_schemas.agent_fix import (
    HELD_BACK_VERIFIED_MIN,
    CodingAgentReader,
)
from simulate.selectors.agent_fix import FINISHED_RUN_STATES
from simulate.services.harness_versioning.read import locked_version_ref
from simulate.services.hosted_harness import HostedHarnessError
from simulate.services.hosted_harness_gateway import (
    AUTHORING_FAILED,
    BUNDLE_SOURCE_STALE,
    RUNTIME_VALIDATION_FAILED,
    UNKNOWN_FAILURE_CAUSE,
    FailureCause,
    closed_failure_cause,
)
from simulate.services.hosted_harness_ingestion import graded_call_receipt
from simulate.services.run_compare import trial_verdict

# A verify run's payload metadata key: the locked version whose test split it held
# back. A verify without one held back a sample.
VERIFY_LOCKED_VERSION_KEY = "held_back_locked_version_id"
# A verify run's payload metadata key: how many of the lock's test split it left out
# because a scoped agent read them or a full-access read stamp covered them.
VERIFY_READ_LEFT_OUT_KEY = "held_back_read_left_out"
# A verify run's payload metadata key: total held-back cases available before capping
# to one run's execution cap, set only when the held-back set exceeded that cap.
VERIFY_HELD_BACK_TOTAL_KEY = "held_back_total_cases"
# A verify that ended in one of these may be followed by another of the same version;
# the partial unique constraint on verify runs leaves them out too.
VERIFY_RETRYABLE_STATES = (
    HostedHarnessJob.State.FAILED,
    HostedHarnessJob.State.CANCELED,
)


@dataclass(frozen=True)
class HeldBack:
    suite_version_id: UUID
    # Every case ever held back, so a suite that drops one never shows it again; a
    # verify runs those still in ``suite_version_id``.
    scenario_keys: tuple[str, ...]
    # Every other case of a suite the set was carried to: a coding agent may read them.
    seen_keys: tuple[str, ...]
    # The seen cases a coding agent was served: every seen case at its latest call. A
    # lock never holds one of them back, since the agent already read it.
    read_keys: tuple[str, ...]
    # The locked version of the default pair the set was chosen on, whose test split
    # it holds back; None off one.
    locked_version_id: UUID | None


def malformed_held_back() -> HostedHarnessError:
    return HostedHarnessError(
        "held_back_invalid",
        "Cannot read or verify these cases because the stored held-back set is malformed.",
        status_code=409,
    )


def held_back(environment: HostedHarnessJob) -> HeldBack | None:
    """The environment's held-back cases, or ``None`` before any were chosen.

    Strict: a stored set that is not a mapping, or whose keys are not lists of
    strings, raises ``held_back_invalid``. It is never read as absent or coerced,
    so no caller samples, carries or marks a replacement over it."""
    metadata = (environment.payload or {}).get("metadata", {})
    try:
        if not isinstance(metadata, Mapping):
            raise ValueError("invalid metadata")
        if HELD_BACK_METADATA_KEY not in metadata:
            return None
        stored = metadata[HELD_BACK_METADATA_KEY]
        if not isinstance(stored, Mapping):
            raise ValueError("invalid set")
        for field in ("scenario_keys", "seen_keys", "read_keys"):
            keys = stored.get(field, [])
            if not isinstance(keys, list) or not all(isinstance(k, str) for k in keys):
                raise ValueError("invalid case keys")
        locked_version_id = stored.get("locked_version_id")
        return HeldBack(
            suite_version_id=UUID(str(stored["suite_version_id"])),
            scenario_keys=tuple(stored["scenario_keys"]),
            seen_keys=tuple(stored.get("seen_keys", [])),
            read_keys=tuple(stored.get("read_keys", [])),
            locked_version_id=(
                UUID(str(locked_version_id)) if locked_version_id else None
            ),
        )
    except (KeyError, ValueError) as exc:
        raise malformed_held_back() from exc


def coding_agent_key(request: Any) -> OrgApiKey | None:
    """The coding agent API key the request authenticated with, else ``None``."""
    return request.org_api_key if is_coding_agent_key(request) else None


# The MCP tool groups a coding agent signs in with. Each tool in them reads no case the
# environment holds back from such a sign-in (agent_fix_outside.cases_readable); a group
# joins only once every tool in it has been checked.
CODING_AGENT_TOOL_GROUPS = frozenset({"epoch", "context"})


def coding_agent_reader(request: Any) -> CodingAgentReader | None:
    """The kind of coding agent the request comes from, when it cannot read every case
    of a run: its scoped key, or an MCP OAuth sign-in granted only CODING_AGENT_TOOL_GROUPS.
    None for any other caller, a person's session and a full-scope sign-in included."""
    if coding_agent_key(request) is not None:
        return "coding_agent_key"
    scopes = getattr(request, "mcp_oauth_scopes", None)
    if scopes is not None and scopes <= CODING_AGENT_TOOL_GROUPS:
        return "coding_agent_mcp"
    return None


def refuse_coding_agent_split(request: Any, split: str | None) -> None:
    """A coding agent runs every scenario: a split, planned or run, would tell it which
    cases are held back in the test split."""
    if split is not None and coding_agent_key(request) is not None:
        raise HostedHarnessError(
            "split_not_for_coding_agent",
            "A coding agent runs every scenario. Leave out the split.",
            status_code=422,
        )


def refusal_body(exc: Any, request: Any) -> dict[str, Any]:
    """A refusal as the caller may read it: a coding agent never gets the readiness
    selection, which names every requested case, held-back ones included."""
    body: dict[str, Any] = exc.as_dict()
    if coding_agent_key(request) is not None:
        body.pop("selection", None)
    return body


def _filter_fault_targets(
    targets: list[Any],
    kept_actors: Sequence[Mapping[str, Any]],
    dropped_actors: Sequence[Mapping[str, Any]],
) -> list[Any]:
    """Recompute or trim fault_targets approval options after dropping actors."""
    from simulate.services.harness_actor_rules import ActorRecord
    from simulate.services.scenario_faults import (
        APPROVAL_REQUIRED,
        approval_options,
        fault_modes,
    )

    if any(actor.get("permitted_actions") for actor in (*kept_actors, *dropped_actors)):
        kept_cast: list[ActorRecord] = [
            cast(ActorRecord, dict(actor)) for actor in kept_actors
        ]
        rebuilt: list[Any] = []
        for target in targets:
            if not isinstance(target, Mapping):
                rebuilt.append(target)
                continue
            approvals = approval_options(str(target.get("action") or ""), kept_cast)
            rebuilt.append(
                {
                    **target,
                    "modes": fault_modes(
                        reachable=bool(target.get("reachable")),
                        writes=bool(target.get("writes")),
                        approvals=approvals,
                    ),
                }
            )
        return rebuilt

    kept_names = {
        str(actor.get("name") or actor.get("id") or "")
        for actor in kept_actors
        if actor.get("name") or actor.get("id")
    }
    dropped_names = {
        str(actor.get("name") or actor.get("id") or "")
        for actor in dropped_actors
        if actor.get("name") or actor.get("id")
    } - kept_names
    if not dropped_names:
        return targets

    trimmed: list[Any] = []
    for target in targets:
        if not isinstance(target, Mapping) or not isinstance(target.get("modes"), list):
            trimmed.append(target)
            continue
        modes: list[Any] = []
        for mode in target["modes"]:
            if (
                not isinstance(mode, Mapping)
                or mode.get("mode") != APPROVAL_REQUIRED
                or not isinstance(mode.get("approval_options"), list)
            ):
                modes.append(mode)
                continue
            kept_options: list[dict[str, Any]] = []
            for option in mode["approval_options"]:
                if not isinstance(option, Mapping):
                    continue
                value = str(option.get("value") or "")
                label = str(option.get("label") or "")
                prefix = f"{value}, by "
                if label.startswith(prefix):
                    holders = [
                        holder
                        for holder in label[len(prefix) :].split(", ")
                        if holder and holder not in dropped_names
                    ]
                    if not holders:
                        continue
                    kept_options.append(
                        {**option, "label": f"{prefix}{', '.join(holders)}"}
                    )
                else:
                    kept_options.append(dict(option))
            if kept_options:
                modes.append({**mode, "approval_options": kept_options})
        trimmed.append({**target, "modes": modes})
    return trimmed


def detail_without(detail: dict[str, Any], keys: Collection[str]) -> dict[str, Any]:
    """An environment detail read with the ``keys`` scenarios taken out: their rows,
    their authoring results, the personas and actors only they use, the checks only
    they make, and the counts of each."""
    hidden = set(keys)
    if not hidden:
        return detail
    rows = detail["scenarios"]
    scenarios = [row for row in rows if row["scenario_key"] not in hidden]
    shown_goals = {goal["name"] for row in scenarios for goal in row["sub_goals"]}
    hidden_goals = {
        goal["name"]
        for row in rows
        if row["scenario_key"] in hidden
        for goal in row["sub_goals"]
    } - shown_goals
    shown_actor_counts: dict[str, int] = {}
    for row in scenarios:
        for actor in row.get("actors") or []:
            if isinstance(actor, Mapping) and actor.get("id"):
                actor_id = str(actor["id"])
                shown_actor_counts[actor_id] = shown_actor_counts.get(actor_id, 0) + 1
    hidden_only_actors = {
        str(actor["id"])
        for row in rows
        if row["scenario_key"] in hidden
        for actor in row.get("actors") or []
        if isinstance(actor, Mapping) and actor.get("id")
    } - set(shown_actor_counts)
    overview = {
        **detail["overview"],
        "scenario_count": max(
            0, detail["overview"]["scenario_count"] - (len(rows) - len(scenarios))
        ),
    }
    shown = {**detail, "overview": overview, "scenarios": scenarios}
    evaluations = detail["evaluations"]
    shown["evaluations"] = {
        **evaluations,
        "results": [
            one for one in evaluations["results"] if one["scenario_key"] not in hidden
        ],
    }
    if detail["world"] is not None:
        personas = []
        for persona in detail["world"]["personas"]:
            kept = [key for key in persona["scenario_keys"] if key not in hidden]
            if kept:
                personas.append({**persona, "scenario_keys": kept})
        shown["world"] = {**detail["world"], "personas": personas}
        if overview.get("personas_count") is not None:
            overview["personas_count"] = len(personas) or None
    contract = detail["contract"]
    if contract is not None:
        updated_contract: dict[str, Any] = dict(contract)
        contract_changed = False
        if hidden_goals:
            goals = [
                goal
                for goal in contract["sub_goals"]
                if goal["name"] not in hidden_goals
            ]
            updated_contract["sub_goals"] = goals
            contract_changed = True
            if overview.get("sub_goals_count") is not None:
                overview["sub_goals_count"] = len(goals)
        raw_call_actors = contract.get("call_actors")
        if isinstance(raw_call_actors, list):
            kept_actors: list[dict[str, Any]] = []
            dropped_actors: list[Mapping[str, Any]] = []
            for entry in raw_call_actors:
                if not isinstance(entry, Mapping):
                    continue
                actor_id = str(entry.get("id") or "")
                if actor_id in hidden_only_actors:
                    dropped_actors.append(entry)
                    continue
                kept_actors.append(
                    {
                        **entry,
                        "scenarios_count": shown_actor_counts.get(actor_id, 0),
                    }
                )
            updated_contract["call_actors"] = kept_actors
            contract_changed = True
            if dropped_actors and isinstance(contract.get("fault_targets"), list):
                updated_contract["fault_targets"] = _filter_fault_targets(
                    contract["fault_targets"], kept_actors, dropped_actors
                )
            if shown.get("actors_tab") == "list" and not kept_actors:
                shown["actors_tab"] = None
        if contract_changed:
            shown["contract"] = updated_contract
    return shown


# What a coding agent's read of its own run keeps: the fields fi reads to follow a run
# and count its results. The rest goes, the stage outputs first: they hold every case
# of the run's suite, held-back ones included.
_RUN_FIELDS = ("status", "receipts", "consumption", "platform")
_RUN_JOB_FIELDS = ("job_id", "run_id", "run_test_id", "test_execution_id")
_RUN_METADATA_FIELDS = (
    "environment_job_id",
    "selected_scenario_keys",
    "trials",
    "rerun_execution_keys",
    "version_pins",
)
# A failure's details hold the guest's logs, and a certify on a cache miss runs every
# case of the suite there, held-back ones included; only these fields stay, and a cause
# only as a value from the closed set.
_RUN_FAILURE_FIELDS = ("domain", "stage", "code", "message")
# A run that stopped because a process it needs didn't start in time records this closed code,
# without a cause: the run cannot tell which process it was, so the words don't say.
START_TIMEOUT_CODE = "depends_on_timeout"
START_TIMEOUT_LINE = (
    "Stopped — a service this run needs didn't start in time. Run it again."
)
# The message a coding agent reads instead of the stored one, which can end with what
# the guest printed: the label of its code.
_FAILURE_LABELS = {
    "authoring_runtime_validation_failed": RUNTIME_VALIDATION_FAILED,
    "authoring_failed": AUTHORING_FAILED,
    "bundle_source_mismatch": BUNDLE_SOURCE_STALE,
    START_TIMEOUT_CODE: START_TIMEOUT_LINE,
}
# What each cause means and what to do next, in plain words; the stable code stays beside it.
CAUSE_WORDS = {
    FailureCause.AGENT_EXITED_BEFORE_READY: (
        "Didn't start — the agent exited before it was ready. "
        "Fix the crash on startup, then push a new agent version."
    ),
    FailureCause.AGENT_NOT_READY_IN_TIME: (
        "Didn't start in time — the agent wasn't ready within the limit. "
        "Run it again; if it repeats, make it start or listen sooner."
    ),
    FailureCause.DEPENDENCY_NOT_READY_IN_TIME: (
        "Didn't start in time — a service this run needs wasn't ready within the limit. "
        "Run it again."
    ),
    FailureCause.CHAT_TARGET_TIMEOUT: (
        "Stopped — the agent didn't reply to a message in time. "
        "Run it again. If it repeats, make the agent reply faster."
    ),
    FailureCause.CHAT_TARGET_REFUSED: (
        "Stopped — the agent refused the connection. "
        "Check that it listens on the port it was given, then push a new agent version."
    ),
    FailureCause.CHAT_TARGET_FAILED: (
        "Stopped: your agent started but returned no reply to the test message. "
        "Verify your entrypoint reads input and outputs a response locally, then retry."
    ),
    FailureCause.CHAT_INGRESS_UNSUPPORTED: (
        "Unsupported chat interface — the agent runs as an interactive console or has no "
        "noninteractive chat entrypoint. Expose an HTTP endpoint, callable, or noninteractive "
        "CLI command, then push a new agent version."
    ),
    FailureCause.EGRESS_BLOCKED: egress_blocked_message(),
    FailureCause.VOICE_TRANSPORT_UNSUPPORTED: (
        "This agent's voice transport isn't one we can connect to yet. "
        "Changing the repo won't fix this today."
    ),
    FailureCause.VOICE_AGENT_NEVER_ANSWERED: (
        "Stopped — the voice agent never answered the call. "
        "Check that the voice endpoint is reachable and answers incoming calls, "
        "then run it again."
    ),
    FailureCause.VOICE_AGENT_NEVER_SPOKE: (
        "Stopped — the voice agent connected but never spoke. "
        "Check that the agent greets or responds on the call, then run it again."
    ),
    FailureCause.TOOL_NOT_BOUND: (
        "We couldn't connect your agent's tools to the test world. "
        "Your agent started and answered, so this isn't a start-up problem. "
        "Change the unbindable tools to a shape the world can bind, then build again."
    ),
    FailureCause.CAPABILITY_LOST: (
        "Stopped — a capability this run needed was lost during the run, "
        "not because of an agent failure. Run it again."
    ),
    # No guest text reaches the reader, so the next step is the reader's own.
    UNKNOWN_FAILURE_CAUSE: (
        "We couldn't run this agent version in its environment. "
        "Run it again; if it repeats, start the agent on your own machine and check "
        "that it comes up."
    ),
}


def failure_cause(failure: Mapping[str, Any]) -> str | None:
    """The cause a failure reads with: its own from the closed set (``unknown`` for a value
    outside it), or None when it recorded none. Nothing else decides it: the message can carry
    what the guest printed."""
    return closed_failure_cause(failure["cause"]) if "cause" in failure else None


def has_plain_words(failure: Mapping[str, Any]) -> bool:
    """Whether a person's failure gets product wording instead of the recorded diagnostic."""
    return (
        failure_cause(failure) is not None
        or failure.get("code") in (START_TIMEOUT_CODE, EGRESS_BLOCKED)
        or (
            failure.get("domain") == "infrastructure"
            and failure.get("retryable") is not False
        )
    )


def coding_agent_failure_message(failure: Mapping[str, Any]) -> str:
    """A failure's message as a coding agent and a call row read it: when the failure has a
    cause, what it means and what to do, with a named cause's code last; otherwise fixed text
    for its code. An unknown cause reads as words only: the machine field still says it."""
    if failure.get("code") == EGRESS_BLOCKED:
        return egress_blocked_message(blocked_hosts_from(failure))
    cause = failure_cause(failure)
    if cause == UNKNOWN_FAILURE_CAUSE:
        return CAUSE_WORDS[cause]
    if cause == FailureCause.EGRESS_BLOCKED:
        words = egress_blocked_message(blocked_hosts_from(failure))
        return f"{words} (cause: {cause})"
    if cause is not None:
        return f"{CAUSE_WORDS[cause]} (cause: {cause})"
    code = str(failure.get("code") or "failed")
    return _FAILURE_LABELS.get(code, f"The run failed ({code})")


_VALIDATION_LOCATION = re.compile(r"ValidationError: ([\w.*-]+): ([a-z_]+)\b")
_BARE_ERROR_CLASS = re.compile(
    r"^(?:[A-Za-z_][A-Za-z0-9_]*\.)*[A-Z][A-Za-z0-9_]*"
    r"(?:Error|Exception|Warning|Fault):?\s*$"
)
_TRAILING_BARE_ERROR_CLASS = re.compile(
    r"(?:^|[\s:;.-]+)(?:[A-Za-z_][A-Za-z0-9_]*\.)*[A-Z][A-Za-z0-9_]*"
    r"(?:Error|Exception|Warning|Fault):\s*$"
)
_STAGE_LABELS = {
    "provisioning": "provisioning the environment",
    "installing_dependencies": "installing dependencies",
    "generating_environment": "building the environment",
    "building_environment": "building the environment",
    "generating_scenarios": "generating scenarios",
    "validating_scenarios": "validating scenarios",
    "validating_environment": "validating the environment",
    "running": "running the agent",
}


def _clean_failure_detail(message: str) -> str:
    """Strip bare exception class names (such as ``BundleAuthorError:``) with no detail."""
    cleaned = message.strip()
    if not cleaned or _BARE_ERROR_CLASS.match(cleaned):
        return ""
    cleaned = _TRAILING_BARE_ERROR_CLASS.sub("", cleaned).strip(" :;-")
    if not cleaned or _BARE_ERROR_CLASS.match(cleaned):
        return ""
    return cleaned


def _stage_label(failure: Mapping[str, Any]) -> str | None:
    stage = str(failure.get("stage") or "").strip().lower()
    return _STAGE_LABELS.get(stage)


def _is_retryable_platform_failure(failure: Mapping[str, Any]) -> bool:
    return (
        failure.get("domain") == "infrastructure"
        and failure.get("retryable") is not False
    )


def person_failure_message(
    failure: Mapping[str, Any],
    *,
    connectors: Collection[str] = (),
    audience: str = "customer",
) -> str:
    """A failure's message on a person's own run.

    When ``HARNESS_FAILURE_ATTRIBUTION_ENABLED`` is on for a non-staff viewer (L9),
    returns only the platform-owned ``public_failure.message`` — never a raw fallback
    and never a raw guest suffix.
    """
    from simulate.services.harness_failure_attribution import (
        attribution_enabled,
        public_sentence_for_failure,
    )

    if attribution_enabled() and audience != "staff":
        return public_sentence_for_failure(failure)
    if (
        failure.get("code") == EGRESS_BLOCKED
        or failure_cause(failure) == EGRESS_BLOCKED
    ):
        return egress_blocked_message(blocked_hosts_from(failure))
    if failure.get("code") in ("reading_job_invalid", "job_validation_failed"):
        match = _VALIDATION_LOCATION.search(str(failure.get("message") or ""))
        if match:
            location, reason = match.groups()
            if location == "agent" and "livekit" in connectors:
                remedy = "This LiveKit agent needs an agent name and a prompt"
            elif location == "agent" and "phone" in connectors:
                remedy = "This phone agent needs an E.164 phone number and a prompt"
            else:
                remedy = f"Check the {location} field in the job"
            return f"{remedy} before building the environment ({location}: {reason})."
    stage_name = _stage_label(failure)
    if failure_cause(failure) is None:
        if failure.get("code") == START_TIMEOUT_CODE:
            return START_TIMEOUT_LINE
        if has_plain_words(failure):
            if stage_name:
                return (
                    f"Stopped while {stage_name} — a temporary platform issue "
                    "occurred. Run it again; it doesn't count against the agent."
                )
            return (
                "Stopped — an issue occurred while running this. Run it again; "
                "it doesn't count against the agent."
            )
        cleaned = _clean_failure_detail(str(failure.get("message") or ""))
        if not cleaned and stage_name:
            if _is_retryable_platform_failure(failure):
                return (
                    f"Build failed while {stage_name} due to a temporary "
                    "platform issue. Run it again; it doesn't count against "
                    "the agent."
                )
            return (
                f"Build failed while {stage_name}. Check your agent "
                "configuration and logs, then try again."
            )
        return cleaned
    words = coding_agent_failure_message(failure)
    message = str(failure.get("message") or "")
    label = _FAILURE_LABELS.get(str(failure.get("code") or ""))
    if label and message.startswith(f"{label}: "):
        message = message[len(label) + 2 :]
    elif message == label:
        message = ""
    message = _clean_failure_detail(message)
    if not message and failure_cause(failure) == UNKNOWN_FAILURE_CAUSE and stage_name:
        if _is_retryable_platform_failure(failure):
            return (
                f"Failed while {stage_name} due to a temporary platform issue. "
                "Run it again; it doesn't count against the agent."
            )
        return f"Failed while {stage_name}. {words}"
    return f"{words} {message}" if message else words


def coding_agent_run(read: Mapping[str, Any]) -> dict[str, Any]:
    """A run read as a coding agent may see it: only the fields listed above."""
    job = read.get("job") or {}
    metadata = job.get("metadata") or {}
    shown = {name: read[name] for name in _RUN_FIELDS if name in read}
    status = shown.get("status")
    if isinstance(status, Mapping):
        trimmed_status = dict(status)
        if "failure_summary" in trimmed_status:
            trimmed_status["failure_summary"] = None
        failure = trimmed_status.get("failure")
        if isinstance(failure, Mapping):
            cause = failure_cause(failure)
            hosts = (
                blocked_hosts_from(failure)
                if failure.get("code") == EGRESS_BLOCKED
                or cause == FailureCause.EGRESS_BLOCKED
                else []
            )
            trimmed_status["failure"] = {
                **{
                    name: failure[name]
                    for name in _RUN_FAILURE_FIELDS
                    if name in failure
                },
                **({"cause": cause} if cause is not None else {}),
                **({"details": {"blocked_hosts": hosts}} if hosts else {}),
                "message": coding_agent_failure_message(failure),
            }
        shown["status"] = trimmed_status
    return {
        **shown,
        "job": {
            **{name: job.get(name) for name in _RUN_JOB_FIELDS},
            "metadata": {
                name: metadata[name]
                for name in _RUN_METADATA_FIELDS
                if name in metadata
            },
        },
    }


def members_without(
    members: list[dict[str, Any]], keys: Collection[str]
) -> list[dict[str, Any]]:
    """A suite version's members with the ``keys`` scenarios taken out."""
    hidden = set(keys)
    return [member for member in members if member["scenario_key"] not in hidden]


def verify_run(
    environment: HostedHarnessJob, verify_id: UUID
) -> HostedHarnessJob | None:
    """One verify of this environment, by its id."""
    return HostedHarnessJob.no_workspace_objects.filter(
        verify_of=environment, id=verify_id
    ).first()


def version_verify(
    environment: HostedHarnessJob, agent_version_id: UUID
) -> HostedHarnessJob | None:
    """The live or completed verify of one agent version on this environment, if it
    has one. A verify that failed or was canceled does not count: another may follow."""
    return (
        HostedHarnessJob.no_workspace_objects.filter(
            verify_of=environment, agent_version_id=agent_version_id
        )
        .exclude(state__in=VERIFY_RETRYABLE_STATES)
        .first()
    )


def verify_result(run: HostedHarnessJob) -> dict[str, Any]:
    """How an agent version did on the held-back cases, as counts only. A trial passes
    when every sub-goal held and fails on a failed required eval; one nothing decided
    counts as neither. The range is the 95% Wilson interval with a case as the sampling
    unit (via ``scenario_interval``), once the run has finished and enough cases have a
    decided trial. It says how the cases were chosen: a verify that ran before its pair
    was locked held back a sample, and stays one. On a lock it counts the test cases it
    left out because a coding agent had read them, never naming one."""
    from simulate.services.run_reliability_v3 import scenario_interval
    from simulate.services.run_results_v3 import call_outcome
    from simulate.services.run_results_v3_scoring import (
        LiveEvals,
        judged_by_required_evals,
        live_eval_specs,
    )

    metadata = (run.payload or {}).get("metadata") or {}
    locked_version_id = metadata.get(VERIFY_LOCKED_VERSION_KEY)
    lock = (
        HarnessLockedVersion.no_workspace_objects.filter(
            id=locked_version_id, environment__organization_id=run.organization_id
        )
        .values_list("label", "unlocked_at")
        .first()
        if locked_version_id
        else None
    )
    cases = len(metadata.get("selected_scenario_keys") or [])
    live = live_eval_specs(run.run_test_id) if run.run_test_id else LiveEvals()
    configs = {eval_id: one.config for eval_id, one in live.items()}
    specs = {eval_id: one.spec for eval_id, one in live.items()}
    judged_by_required = judged_by_required_evals(live.required_ids())
    passed = failed = total = 0
    by_case: dict[Any, list[int]] = {}
    for execution in (
        HostedHarnessExecution.no_workspace_objects.filter(job=run)
        .select_related("call_execution")
        .only(
            "source_scenario_id",
            "call_execution",
            "call_execution__status",
            "call_execution__eval_outputs",
            "call_execution__call_metadata",
        )
    ):
        total += 1
        call = execution.call_execution
        call_metadata = call.call_metadata or {}
        receipt = graded_call_receipt(call_metadata)
        if not isinstance(receipt, Mapping):
            continue
        verdict = trial_verdict(
            receipt.get("sub_goals"),
            receipt.get("status"),
            receipt.get("failure"),
            harness_status=call_metadata.get("harness_outcome_status"),
            call_outcome=call_outcome(call, configs, specs)
            if judged_by_required
            else None,
            judged=judged_by_required,
        )
        if verdict is True:
            passed += 1
            counts = by_case.setdefault(execution.source_scenario_id, [0, 0])
            counts[0] += 1
            counts[1] += 1
        elif verdict is False:
            failed += 1
            counts = by_case.setdefault(execution.source_scenario_id, [0, 0])
            counts[1] += 1
    rate = None
    if run.state in FINISHED_RUN_STATES and by_case:
        interval = scenario_interval(
            [
                (case_passed, case_decided)
                for case_passed, case_decided in by_case.values()
            ]
        )
        if interval is not None:
            rate = [
                round(interval["low"] / 100, 4),
                round(interval["high"] / 100, 4),
            ]
    return {
        "state": run.state,
        "passed": passed,
        "failed": failed,
        "total": total,
        "trials": int(metadata.get("trials") or 0),
        "held_back_pass_rate": rate,
        "limited_validation": 0 < cases < HELD_BACK_VERIFIED_MIN,
        "held_back_by": "lock" if lock is not None else "sample",
        "locked_version": (
            locked_version_ref(locked_version_id, *lock) if lock is not None else None
        ),
        "read_cases_left_out": int(metadata.get(VERIFY_READ_LEFT_OUT_KEY) or 0),
    }

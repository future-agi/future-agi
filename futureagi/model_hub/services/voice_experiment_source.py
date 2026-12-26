"""Voice agent as an experiment run source.

A voice agent is saved as an HTTP source with http.protocol = "voice" (like an
A2A agent), so the HTTP source workflow claims, cancels, retries and scores its
rows. Only the wait differs: a call takes minutes, so a row is two steps.

1. start_voice_row claims the row, starts one call and returns at once. The
   row stays running; the CallExecution id is kept on the cell.
2. settle_voice_row, run on a workflow timer, reads the call. When it is
   terminal it writes the transcript (or the call's error) as the row's
   output, which the experiment's evaluators score like any text. A row past
   its deadline fails and its call is cancelled.

The provider is reached only through start_call, read_call, cancel_call and
read_call_allowance, so tests replace these four.
"""

import json
from copy import deepcopy

from django.conf import settings

# The setting that bounds one row's call, in seconds.
DEADLINE_SETTING = "EXPERIMENT_VOICE_ROW_DEADLINE_SECONDS"
DEFAULT_DEADLINE_SECONDS = 15 * 60
# The workflow reads a call this often while it runs.
POLL_SECONDS = 20

NOT_FINISHED = (
    "The call did not finish in time and was cancelled. Retry this row, "
    "or check the voice agent."
)
COULD_NOT_START = (
    "The call could not be started. Check the voice agent, then Retry this row."
)
CALL_FAILED = "The call ended before it finished. Retry this row."
NO_TRANSCRIPT = "The call finished without a transcript. Retry this row."
SCENARIO_REQUIRED = (
    "Pick a scenario for this voice agent: each row starts one call from a scenario."
)
VOICE_AGENT_UNAVAILABLE = (
    "The voice agent or scenario is no longer available in this workspace."
)

CALLS_NOT_PLACED = (
    "This server has no worker that places one call per dataset row, so a voice "
    "agent can't run in an experiment. Run it from Simulate instead."
)
# The schedule that places the calls start_call queues.
PLACING_ACTIVITY = "create_call_executions"

_TERMINAL = {"completed", "failed", "cancelled"}


def calls_are_placed():
    """Whether a worker of this server places the calls that start_call queues.

    Without one every row would wait for its deadline and fail.
    """
    from tfc.temporal.schedules.simulate import SIMULATE_SCHEDULES

    return any(
        schedule.activity_name == PLACING_ACTIVITY for schedule in SIMULATE_SCHEDULES
    )


def is_voice(config):
    """Whether a saved source config ({"http": {...}}) is a voice agent."""
    return ((config or {}).get("http") or {}).get("protocol") == "voice"


def row_deadline_seconds():
    value = getattr(settings, DEADLINE_SETTING, DEFAULT_DEADLINE_SECONDS)
    try:
        return max(0, int(value))
    except (TypeError, ValueError):
        return DEFAULT_DEADLINE_SECONDS


# --- Provider seams ------------------------------------------------------------


def read_call_allowance(organization_id, calls):
    """The workspace's call allowance for `calls` calls, from the same read the
    simulate path uses (check_usage). Never writes allowance state.

    Returns {"allowed": bool, "reason": str | None, "remaining": int | None}.
    """
    from simulate.services.test_executor import check_usage

    try:
        result = check_usage(str(organization_id), "voice_call", amount=calls)
    except TypeError:
        result = check_usage(str(organization_id), "voice_call")
    remaining = getattr(result, "remaining", None)
    return {
        "allowed": bool(getattr(result, "allowed", False)),
        "reason": getattr(result, "reason", None),
        "remaining": remaining if isinstance(remaining, int) else None,
    }


def start_call(
    *,
    source_id,
    agent_definition_id,
    scenario_id,
    row_id,
    organization,
    workspace,
    user,
):
    """Queue one simulated call for a dataset row; return its CallExecution id.

    This is the existing simulate path (TestExecutor._execute_call): it writes
    the CallExecution and a CreateCallExecution, and the periodic monitor
    places the call. Nothing here waits for it.
    """
    from django.db import transaction

    from model_hub.models.experiments import ExperimentDatasetTable
    from simulate.models.agent_definition import AgentDefinition
    from simulate.models.run_test import RunTest
    from simulate.models.scenarios import Scenarios
    from simulate.models.test_execution import TestExecution
    from simulate.services.test_executor import TestExecutor
    from tfc.utils.tenant_scope import scope_to_caller

    request = _scope(organization, workspace, user)
    agent = scope_to_caller(
        AgentDefinition.objects.filter(pk=agent_definition_id, deleted=False), request
    ).first()
    scenario = (
        scope_to_caller(
            Scenarios.objects.filter(pk=scenario_id, deleted=False), request
        ).first()
        if scenario_id
        else None
    )
    if agent is None or (scenario_id and scenario is None):
        raise LookupError(VOICE_AGENT_UNAVAILABLE)
    if scenario is None:
        raise LookupError(SCENARIO_REQUIRED)

    with transaction.atomic():
        # One run container per source, shared by its rows.
        edt = ExperimentDatasetTable.no_workspace_objects.select_for_update().get(
            pk=source_id
        )
        config = deepcopy(edt.legacy_prompt_config or {})
        run = config.get("_voice_run") or {}
        run_test = (
            RunTest.objects.filter(pk=run.get("run_test_id"), deleted=False).first()
            if run
            else None
        )
        execution = (
            TestExecution.objects.filter(pk=run.get("test_execution_id")).first()
            if run
            else None
        )
        if run_test is None or execution is None:
            run_test = RunTest.objects.create(
                name=f"Experiment voice run {source_id}",
                agent_definition=agent,
                organization=agent.organization,
                workspace=agent.workspace,
                simulator_agent=scenario.simulator_agent
                if hasattr(scenario, "simulator_agent")
                else None,
            )
            run_test.scenarios.add(scenario)
            execution = TestExecution.objects.create(
                run_test=run_test,
                status=TestExecution.ExecutionStatus.RUNNING,
                total_scenarios=1,
                scenario_ids=[str(scenario.pk)],
                simulator_agent=run_test.simulator_agent,
                agent_definition=agent,
            )
            config["_voice_run"] = {
                "run_test_id": str(run_test.pk),
                "test_execution_id": str(execution.pk),
            }
            edt.legacy_prompt_config = config
            edt.save(update_fields=["legacy_prompt_config"])

    outcome = TestExecutor()._execute_call(
        run_test,
        scenario,
        {"row_id": str(row_id), "metadata": {}},
        execution,
        str(user.pk) if user is not None else None,
    )
    call_id = (outcome or {}).get("call_execution_id")
    if not call_id:
        raise RuntimeError((outcome or {}).get("error") or COULD_NOT_START)
    return str(call_id)


def read_call(call_execution_id):
    """The call's state: {"status", "transcript": [{speaker_role, content}], "error"}."""
    from simulate.models.test_execution import CallExecution, CallTranscript

    call = CallExecution.objects.filter(pk=call_execution_id).first()
    if call is None:
        return {"status": "failed", "transcript": [], "error": "Call not found."}
    status = str(call.status)
    transcript = []
    if status == CallExecution.CallStatus.COMPLETED:
        transcript = [
            {"speaker_role": role, "content": content}
            for role, content in CallTranscript.objects.filter(
                call_execution=call, deleted=False
            )
            .order_by("start_time_ms", "created_at")
            .values_list("speaker_role", "content")
        ]
    return {
        "status": status,
        "transcript": transcript,
        "error": call.error_message or call.ended_reason
        if status in {"failed", "cancelled"}
        else None,
    }


def cancel_call(call_execution_id):
    """End a call that has not finished: its record is cancelled, and so is its
    queued CreateCallExecution. A call the provider already placed ends through
    the existing monitor."""
    from simulate.models.run_test import CreateCallExecution
    from simulate.models.test_execution import CallExecution
    from simulate.utils.ended_reason import EndedReasonSource, end_calls_with_reason

    open_states = [
        CallExecution.CallStatus.PENDING,
        CallExecution.CallStatus.REGISTERED,
        CallExecution.CallStatus.ONGOING,
        CallExecution.CallStatus.ANALYZING,
    ]
    end_calls_with_reason(
        CallExecution.objects.filter(pk=call_execution_id, status__in=open_states),
        "The experiment row's time limit passed.",
        EndedReasonSource.FIXED,
        status=CallExecution.CallStatus.CANCELLED,
    )
    CreateCallExecution.objects.filter(
        call_execution_id=call_execution_id,
        status__in=[CreateCallExecution.CallStatus.PENDING],
    ).update(status=CreateCallExecution.CallStatus.CANCELLED)


def _scope(organization, workspace, user):
    from types import SimpleNamespace

    return SimpleNamespace(
        organization=organization,
        workspace=workspace,
        user=user,
        headers={},
        query_params={},
    )


# --- Allowance, before a run starts -----------------------------------------------


class VoiceCallAllowanceShortfall(ValueError):
    """The run needs more calls than the workspace's allowance has left.

    A ValueError so the create/update routes answer 400 with this message."""


def voice_row_count(experiment, source_ids=None):
    """Calls a submission places: one per row, for each voice source."""
    from model_hub.models.develop_dataset import Row
    from model_hub.models.experiments import ExperimentDatasetTable

    sources = ExperimentDatasetTable.no_workspace_objects.filter(
        experiment=experiment,
        deleted=False,
        legacy_prompt_config__target_type="http",
        legacy_prompt_config__http__protocol="voice",
    )
    if source_ids is not None:
        sources = sources.filter(pk__in=source_ids)
    count = sources.count()
    if not count:
        return 0
    rows = Row.no_workspace_objects.filter(
        dataset_id=experiment.snapshot_dataset_id, deleted=False
    ).count()
    return rows * count


def planned_call_count(experiment, http_plan=None):
    """Calls one submission places. With an HTTP plan (a subset or retry), only
    its voice targets' rows; otherwise every voice source's rows."""
    if not http_plan:
        return voice_row_count(experiment)
    from model_hub.models.experiments import ExperimentDatasetTable

    targets = http_plan.get("targets") or {}
    voice_ids = {
        str(pk)
        for pk in ExperimentDatasetTable.no_workspace_objects.filter(
            pk__in=list(targets),
            experiment=experiment,
            legacy_prompt_config__http__protocol="voice",
        ).values_list("pk", flat=True)
    }
    return sum(len(targets[sid].get("row_ids") or []) for sid in voice_ids)


def ensure_call_allowance(experiment, *, rows=None):
    """Refuse up front, naming the shortfall, when the workspace's call
    allowance cannot cover every call. Reads only; never writes allowance."""
    calls = voice_row_count(experiment) if rows is None else rows
    if not calls:
        return
    dataset = experiment.dataset
    verdict = read_call_allowance(dataset.organization_id, calls)
    remaining = verdict.get("remaining")
    if verdict.get("allowed") and (remaining is None or remaining >= calls):
        return
    left = str(remaining or 0)
    reason = verdict.get("reason")
    raise VoiceCallAllowanceShortfall(
        f"This run needs {calls} call{'s' if calls != 1 else ''} and the workspace has "
        f"{left} left in its call allowance"
        + (f" ({reason})" if reason else "")
        + ". Reduce the rows or raise the allowance, then run again."
    )


# --- Rows ----------------------------------------------------------------------


def _transcript_text(transcript):
    lines = []
    for turn in transcript or []:
        content = str(turn.get("content") or "").strip()
        if content:
            lines.append(f"{turn.get('speaker_role') or 'unknown'}: {content}")
    return "\n".join(lines)


def _error(code, message, retryable=False):
    return {"code": code, "message": message, "retryable": retryable}


def _result(output=None, error=None, latency_ms=None):
    return {
        "output": output,
        "error": error,
        "status_code": None,
        "latency_ms": latency_ms,
    }


def _voice_info(cell):
    from model_hub.services.http_experiment_source import _cell_info

    return _cell_info(cell)


def start_voice_row(experiment_id, source_id, row_id, admission_id):
    """Claim a row, start its call and return at once. The row stays running."""
    from model_hub.models.develop_dataset import Cell
    from model_hub.services.http_experiment_source import (
        _cell_info,
        _http_row,
        claim_http_attempt,
        http_attempt_id,
        persist_http_result,
    )

    experiment, context, source, column, link, values, columns = _http_row(
        experiment_id, source_id, row_id, admission_id
    )
    settings_ = source.legacy_prompt_config["http"]
    attempt = http_attempt_id(admission_id, source.pk, link.snapshot_row_id)
    if not claim_http_attempt(
        source=source,
        row=link.snapshot_row,
        column=column,
        attempt_id=attempt,
        retry=source.legacy_prompt_config["_http_execution"]["retry"],
    ):
        return {"row_id": str(row_id), "status": "BLOCKED"}
    try:
        call_id = start_call(
            source_id=str(source.pk),
            agent_definition_id=settings_["agent_definition_id"],
            scenario_id=settings_.get("scenario_id"),
            row_id=link.source_row_id,
            organization=getattr(context, "organization", None),
            workspace=getattr(context, "workspace", None),
            user=getattr(context, "user", None),
        )
    except LookupError as exc:
        message = str(exc)
    except Exception:  # noqa: BLE001
        message = COULD_NOT_START
    else:
        message = None
    if message is not None:
        cell = persist_http_result(
            source=source,
            row=link.snapshot_row,
            column=column,
            attempt_id=attempt,
            result=_result(error=_error("voice_start", message, True)),
        )
        return {
            "row_id": str(row_id),
            "status": "BLOCKED" if cell is None else "FAILED",
        }
    cell = Cell.no_workspace_objects.filter(
        dataset_id=experiment.snapshot_dataset_id,
        row_id=link.snapshot_row_id,
        column_id=column.pk,
        deleted=False,
    ).first()
    if cell is not None and _cell_info(cell).get("http_attempt_id") == attempt:
        info = _cell_info(cell)
        info["call_execution_id"] = call_id
        info["voice_started_at"] = monotonic_epoch()
        Cell.no_workspace_objects.filter(pk=cell.pk).update(
            value_infos=json.dumps(info)
        )
    return {
        "row_id": str(row_id),
        "status": "RUNNING",
        "call_execution_id": call_id,
    }


def monotonic_epoch():
    """Wall-clock seconds; the deadline survives a worker restart."""
    from time import time

    return time()


def settle_voice_row(experiment_id, source_id, row_id, admission_id):
    """Read a row's call once. Terminal calls write the row; open ones stay
    running until the row's deadline, then the row fails and the call is
    cancelled. Idempotent: safe to run again after a lost reply."""
    from model_hub.models.choices import CellStatus
    from model_hub.models.develop_dataset import Cell
    from model_hub.services.http_experiment_source import (
        _cell_info,
        _http_row,
        http_attempt_id,
        persist_http_result,
    )

    experiment, context, source, column, link, values, columns = _http_row(
        experiment_id, source_id, row_id, admission_id
    )
    attempt = http_attempt_id(admission_id, source.pk, link.snapshot_row_id)
    cell = Cell.no_workspace_objects.filter(
        dataset_id=experiment.snapshot_dataset_id,
        row_id=link.snapshot_row_id,
        column_id=column.pk,
        deleted=False,
    ).first()
    info = _cell_info(cell) if cell is not None else {}
    if info.get("http_attempt_id") != attempt:
        return {"row_id": str(row_id), "status": "BLOCKED"}
    if cell.status in {CellStatus.PASS.value, CellStatus.ERROR.value}:
        return {
            "row_id": str(row_id),
            "status": "COMPLETED" if cell.status == CellStatus.PASS.value else "FAILED",
        }
    call_id = info.get("call_execution_id")
    if not call_id:
        # Claimed, but no call was recorded: nothing to wait for.
        return {"row_id": str(row_id), "status": "BLOCKED"}

    def finish(result):
        saved = persist_http_result(
            source=source,
            row=link.snapshot_row,
            column=column,
            attempt_id=attempt,
            result=result,
        )
        if saved is None:
            return {"row_id": str(row_id), "status": "BLOCKED"}
        return {
            "row_id": str(row_id),
            "status": "COMPLETED"
            if saved.status == CellStatus.PASS.value
            else "FAILED",
        }

    state = read_call(call_id)
    status = state.get("status")
    started = info.get("voice_started_at") or monotonic_epoch()
    elapsed_ms = max(0.0, (monotonic_epoch() - started) * 1000)
    if status == "completed":
        text = _transcript_text(state.get("transcript"))
        if not text:
            return finish(
                _result(
                    error=_error("voice_no_transcript", NO_TRANSCRIPT, True),
                    latency_ms=elapsed_ms,
                )
            )
        return finish(_result(output=text, latency_ms=elapsed_ms))
    if status in {"failed", "cancelled"}:
        reason = str(state.get("error") or "").strip()
        message = f"{CALL_FAILED} ({reason})" if reason else CALL_FAILED
        return finish(
            _result(error=_error("voice_call", message, True), latency_ms=elapsed_ms)
        )
    if elapsed_ms / 1000 >= row_deadline_seconds():
        try:
            cancel_call(call_id)
        except Exception:  # noqa: BLE001, S110
            pass
        return finish(
            _result(
                error=_error("voice_deadline", NOT_FINISHED, True),
                latency_ms=elapsed_ms,
            )
        )
    return {"row_id": str(row_id), "status": "RUNNING"}

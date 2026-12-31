"""Read models for the v3 simulation run results surface."""

from __future__ import annotations

import ast
import json
import math
import re
from collections import defaultdict
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime
from typing import Any, NamedTuple, cast, get_args

from django.core.cache import cache
from django.db import connections, router
from django.db.models import F, Max
from django.utils import timezone

from model_hub.models.develop_dataset import Cell
from simulate.constants.hosted_harness import (
    EGRESS_BLOCKED,
    REGISTRY_TRIAL_FAILURES,
    SCENARIO_FAILURE_CODES,
    blocked_hosts_from,
    egress_blocked_message,
    failure_domain_of,
)
from simulate.models import (
    CallExecution,
    HostedHarnessExecution,
    HostedHarnessJob,
    HostedHarnessReceipt,
    HostedHarnessScenario,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.selectors.live_run_status import (
    resolve_call_scenario_name,
)
from simulate.serializers.hosted_harness import HARNESS_FAILURE_DOMAINS
from simulate.services.call_provider import (
    call_agent_provider,
    call_agent_provider_expression,
)
from simulate.services.harness_eval_suggestions import is_required
from simulate.services.harness_evals import runnable_eval_config_ids
from simulate.services.harness_scenarios import (
    NOISE_LABELS,
    authored_scenarios_for_calls,
    call_row_metadata,
    level_label,
    pinned_scenarios,
)
from simulate.services.harness_workers import recorded_worker_names
from simulate.services.hosted_harness_ingestion import (
    STARTED_BY_KEY,
    STARTED_BY_TASK,
    SUB_GOAL_PASSED,
    UNVERIFIED_KEY,
    WORLD_ACTIONS_KEY,
    format_check_broken_message,
    graded_call_receipt,
    sub_goal_result,
    withheld_sub_goals,
)
from simulate.services.run_results_v3_expressions import NUMERIC_JSON_PATTERN
from simulate.services.run_results_v3_scoring import (
    CANCELLED_CALL_STATUSES,
    ERRORED_EVAL_STATUSES,
    HARNESS_ERROR,
    HARNESS_FAILED,
    HARNESS_INCONCLUSIVE,
    HARNESS_NO_SCORE,
    HARNESS_PASSED,
    NATIVE_FAILED,
    NATIVE_PASSED,
    SKIPPED_EVAL_STATUSES,
    SKIPPED_HARNESS_STATUSES,
    EvalScoringSpec,
    LiveEvals,
    applied_pass_threshold,
    judge_stored_eval,
    judged_by_required_evals,
    resolve_eval_scoring_spec,
)
from simulate.services.scoring_status import (
    SCORING_META_KEYS,
    CallScoring,
    derive_call_scoring,
    normalize_eval_entry,
    scoring_input_from_call,
)
from simulate.types import (
    SubGoalEntry,
    SubGoalUnscored,
    SubGoalVerdict,
    is_worker_subject,
    worker_subject_id,
)
from simulate.utils.eval_summary import iter_live_eval_outputs
from simulate.utils.processing_outcomes import (
    CONCURRENCY_LIMIT_REASON,
    HARNESS_VERDICT_WITHHELD_KEY,
    REASON_INPUT_MISSING,
    SILENT_AGENT_SKIP_REASON,
    is_concurrency_limit_failure,
    is_harness_verdict_withheld,
)
from simulate.utils.scenario_rows import org_cells
from simulate.utils.template_rows import (
    is_detached_from_template_row,
    kept_template_row_data,
)

OUTCOME_LABELS = {
    "queued": "Queued",
    "in_progress": "In progress",
    "passed": "Passed",
    "failed": "Failed",
    "inconclusive": "Inconclusive",
    "no_score": "No score",
    "error": "Error",
    # Stopped by the user: neither an error nor a failure.
    "cancelled": "Cancelled",
}

# The call fields and call_metadata keys build_call_rows reads; a page loads only these.
CALL_ROW_FIELDS = (
    "id",
    "test_execution",
    "scenario",
    "row_id",
    "status",
    "simulation_call_type",
    "eval_outputs",
    "provider_call_data",
    "conversation_metrics_data",
    "avg_agent_latency_ms",
    "started_at",
    "completed_at",
    "duration_seconds",
    "avg_stop_time_after_interruption_ms",
    "ai_interruption_count",
    "customer_cost_cents",
    "stt_cost_cents",
    "llm_cost_cents",
    "tts_cost_cents",
    "storage_cost_cents",
    "ended_reason",
    "error_message",
    # Read by the call's scoring input.
    "created_at",
    "ended_at",
    "overall_score",
)
CALL_ROW_SCENARIO_FIELDS = ("name", "metadata", "scenario_type", "dataset_id")
SCENARIO_TITLE_METADATA_KEYS = (
    "title",
    "display_name",
    "summary",
    "scenario_title",
    "description",
    "name",
    "evidence",
)
CALL_ROW_METADATA_KEYS = (
    "row_data",
    "row_id",
    "persona",
    "persona_attribution",
    # Read together to tell which row's values a result carries.
    "scenario_name",
    "template_row_data_replaced",
    "template_row_id_replaced",
    "use_case",
    "goal",
    "hosted_harness_receipt",
    UNVERIFIED_KEY,
    "sub_goals",
    "conversation_branch",
    "harness_outcome_status",
    "harness_scenario_key",
    "harness_trial_index",
    "processing_skipped",
    "processing_skip_reason",
    HARNESS_VERDICT_WITHHELD_KEY,
    STARTED_BY_KEY,
    *SCENARIO_TITLE_METADATA_KEYS,
    *SCORING_META_KEYS,
)


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    try:
        number = float(value)
    except OverflowError:
        # An integer no float can hold reads like any other invalid number.
        return None
    return number if math.isfinite(number) else None


def _csat_score(metrics: Any) -> float | None:
    value = metrics.get("csat_score") if isinstance(metrics, dict) else None
    if isinstance(value, str) and re.fullmatch(NUMERIC_JSON_PATTERN, value):
        value = float(value)
    score = _number(value)
    return score if score is not None and 0 <= score <= 10 else None


def _truth_value(eval_data: Any) -> bool | None:
    outcome = _eval_outcome(eval_data)
    if outcome == "passed":
        return True
    if outcome == "failed":
        return False
    return None


def _scoring_spec(
    config: SimulateEvalConfig, specs: dict[str, EvalScoringSpec] | None
) -> EvalScoringSpec:
    """Resolve a config's spec, memoised in ``specs`` when a caller passes one."""
    if specs is None:
        return resolve_eval_scoring_spec(config)
    key = str(config.id)
    if key not in specs:
        specs[key] = resolve_eval_scoring_spec(config)
    return specs[key]


def _eval_outcome(
    eval_data: Any,
    config: SimulateEvalConfig | None = None,
    specs: dict[str, EvalScoringSpec] | None = None,
) -> str | None:
    if not isinstance(eval_data, dict):
        return None
    status = str(eval_data.get("status") or "").strip().lower()
    if status in ERRORED_EVAL_STATUSES:
        return "error"
    if status in SKIPPED_EVAL_STATUSES:
        return "skipped"
    if status == "pending":
        return None
    value = eval_data.get("output")
    if config is None:
        if isinstance(value, bool):
            return "passed" if value else "failed"
        if isinstance(value, str):
            normalized = value.strip().lower()
            if normalized in NATIVE_PASSED:
                return "passed"
            if normalized in NATIVE_FAILED:
                return "failed"
        return None

    return judge_stored_eval(eval_data, _scoring_spec(config, specs)).outcome


def _call_verdict(
    eval_data: Any,
    config: SimulateEvalConfig | None,
    specs: dict[str, EvalScoringSpec] | None,
) -> str | None:
    """An eval's verdict as the call's outcome reads it: an eval whose input was
    empty never ran, so the call is not scored without it."""
    if (
        isinstance(eval_data, dict)
        and eval_data.get("reason_code") == REASON_INPUT_MISSING
    ):
        return "error"
    return _eval_outcome(eval_data, config, specs)


def _required_eval_outcomes(
    call: CallExecution,
    live_eval_configs: dict[str, SimulateEvalConfig],
    specs: dict[str, EvalScoringSpec] | None,
) -> set[str | None]:
    return {
        _call_verdict(data, config, specs)
        for eval_id, data in iter_live_eval_outputs(
            call.eval_outputs, set(live_eval_configs)
        )
        if (config := live_eval_configs.get(str(eval_id))) is not None
        and is_required(config)
    }


def call_outcome(
    call: CallExecution,
    live_eval_configs: dict[str, SimulateEvalConfig],
    specs: dict[str, EvalScoringSpec] | None = None,
) -> str:
    metadata = call_row_metadata(call)
    metadata = metadata if isinstance(metadata, dict) else {}
    harness_outcome = str(metadata.get("harness_outcome_status") or "").lower()
    if call.status in {
        CallExecution.CallStatus.PENDING,
        CallExecution.CallStatus.REGISTERED,
    }:
        return "queued"
    if call.status in {
        CallExecution.CallStatus.ONGOING,
        CallExecution.CallStatus.ANALYZING,
    }:
        return "in_progress"
    if (
        call.status in CANCELLED_CALL_STATUSES
        and harness_outcome not in SKIPPED_HARNESS_STATUSES
    ):
        return "cancelled"
    receipt = metadata.get("hosted_harness_receipt")
    failure = receipt.get("failure") if isinstance(receipt, dict) else None
    if (
        harness_outcome in HARNESS_ERROR
        and isinstance(failure, dict)
        and failure.get("domain") == "agent"
    ):
        # The trial ended on the agent's own failure (it stalled, it hung up): the agent failed it.
        return "failed"
    if harness_outcome in HARNESS_ERROR:
        return "error"
    if call.status in {
        CallExecution.CallStatus.FAILED,
        CallExecution.CallStatus.CANCELLED,
    }:
        return "error"
    if not call.eval_outputs and is_concurrency_limit_failure(
        getattr(call, "ended_reason", None), getattr(call, "error_message", None)
    ):
        return "error"
    if call.status != CallExecution.CallStatus.COMPLETED:
        return "inconclusive"

    withheld = is_harness_verdict_withheld(metadata)
    required: set[str | None] = set()
    if judged_by_required_evals(
        [eval_id for eval_id, one in live_eval_configs.items() if is_required(one)]
    ):
        if harness_outcome in HARNESS_FAILED:
            return "failed"
        required = _required_eval_outcomes(call, live_eval_configs, specs)
        if (
            harness_outcome
            in (*HARNESS_NO_SCORE, *HARNESS_INCONCLUSIVE, *HARNESS_PASSED)
            and "failed" in required
        ):
            return "failed"
        if (
            harness_outcome
            in (*HARNESS_NO_SCORE, *HARNESS_INCONCLUSIVE, *HARNESS_PASSED)
            and withheld
        ):
            return "inconclusive"
        if harness_outcome in HARNESS_NO_SCORE:
            return "no_score"
        if harness_outcome in HARNESS_INCONCLUSIVE:
            return "inconclusive"
        if harness_outcome in HARNESS_PASSED:
            return (
                "inconclusive"
                if ("error" in required or "skipped" in required)
                else "passed"
            )
    verdicts = [
        verdict
        for eval_id, data in iter_live_eval_outputs(
            call.eval_outputs, set(live_eval_configs)
        )
        # A worker's own check is shown beside the task's verdict, never part of the call's outcome.
        if not (isinstance(data, dict) and is_worker_subject(data.get("subject")))
        and (verdict := _call_verdict(data, live_eval_configs.get(str(eval_id)), specs))
        is not None
    ]
    if harness_outcome in HARNESS_FAILED or "failed" in verdicts:
        return "failed"
    if withheld:
        return "inconclusive"
    # Platform evals arrive after the receipt; one that passed scores the call.
    if harness_outcome in HARNESS_NO_SCORE and "passed" not in verdicts:
        return "no_score"
    if "error" in verdicts or "skipped" in required:
        return "inconclusive"
    if harness_outcome in HARNESS_INCONCLUSIVE:
        return "inconclusive"
    if harness_outcome in HARNESS_PASSED:
        return "passed"
    if "passed" in verdicts:
        return "passed"
    return "inconclusive"


def function_calls(call: CallExecution) -> list[dict[str, Any]]:
    """Provider-recorded function calls without provider internals; a hosted call's world actors' actions follow the
    agent's calls, each with its `actor_id`."""
    return recorded_calls(call.provider_call_data, call.call_metadata)


def recorded_calls(provider_data: object, metadata: object) -> list[dict[str, Any]]:
    """`function_calls` from a call's stored provider data and metadata, so an earlier attempt's snapshot reads alike."""
    calls: list[dict[str, Any]] = []
    for payload in (provider_data if isinstance(provider_data, dict) else {}).values():
        if not isinstance(payload, dict) or not isinstance(
            payload.get("tool_calls"), list
        ):
            continue
        calls.extend(item for item in payload["tool_calls"] if isinstance(item, dict))
    actions = (metadata if isinstance(metadata, dict) else {}).get(WORLD_ACTIONS_KEY)
    calls.extend(one for one in actions or [] if isinstance(one, dict))
    return calls


def _structured_value(value: Any) -> Any:
    if isinstance(value, str):
        value = value.strip()
        if not value:
            return None
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            try:
                return ast.literal_eval(value)
            except (ValueError, SyntaxError):
                return value
    return value


def _persona_details(value: Any) -> dict[str, Any] | None:
    value = _structured_value(value)
    if isinstance(value, str):
        return {"name": value, "voice": None, "age": None, "traits": []}
    if not isinstance(value, dict):
        return None

    name = next(
        (
            str(value[key])
            for key in ("name", "persona", "label", "title")
            if value.get(key)
        ),
        None,
    )
    voice = value.get("voice") or value.get("voice_description")
    if not voice:
        voice_parts = [value.get("accent"), value.get("gender")]
        voice = " ".join(str(part) for part in voice_parts if part) or None
    age = value.get("age") or value.get("age_group")
    traits = value.get("traits") or value.get("characteristics")
    if not traits:
        traits = [value.get("personality"), value.get("communication_style")]
    if isinstance(traits, str):
        traits = [item.strip() for item in traits.split(",") if item.strip()]
    elif isinstance(traits, (tuple, set)):
        traits = list(traits)
    elif not isinstance(traits, list):
        traits = []
    traits = [str(item) for item in traits if item]
    return {
        "name": name,
        "voice": str(voice) if voice else None,
        "age": str(age) if age is not None else None,
        "traits": traits,
    }


def _attach_harness_attempt_numbers(
    calls: Sequence[CallExecution],
    executions: Sequence[HostedHarnessExecution],
) -> None:
    if not executions:
        return
    calls_by_id = {call.id: call for call in calls}
    multi_attempt_executions = [
        execution
        for execution in executions
        if int(getattr(execution, "job_attempt_number", 1) or 1) > 1
    ]
    if not multi_attempt_executions:
        for execution in executions:
            call = calls_by_id.get(execution.call_execution_id)
            if call is not None:
                call._harness_attempt_number = 1  # type: ignore[attr-defined]
        return
    exec_ids = [execution.id for execution in multi_attempt_executions]
    max_receipt_attempt_by_exec = {
        row["execution_id"]: int(row["max_attempt"] or 1)
        for row in HostedHarnessReceipt.all_objects.filter(execution_id__in=exec_ids)
        .values("execution_id")
        .annotate(max_attempt=Max("attempt_number"))
    }
    job_ids = {execution.job_id for execution in multi_attempt_executions}
    job_payloads = dict(
        HostedHarnessJob.no_workspace_objects.filter(id__in=job_ids).values_list(
            "id", "payload"
        )
    )
    for execution in executions:
        call = calls_by_id.get(execution.call_execution_id)
        if call is None:
            continue
        receipt_attempt = max_receipt_attempt_by_exec.get(execution.id)
        if receipt_attempt is not None:
            call._harness_attempt_number = max(1, receipt_attempt)  # type: ignore[attr-defined]
            continue
        attempt_num = max(1, int(getattr(execution, "job_attempt_number", 1) or 1))
        if attempt_num > 1:
            payload = job_payloads.get(execution.job_id)
            meta = payload.get("metadata") if isinstance(payload, Mapping) else None
            rerun_keys = (
                meta.get("rerun_execution_keys") if isinstance(meta, Mapping) else None
            )
            if isinstance(rerun_keys, list) and execution.execution_key in rerun_keys:
                call._harness_attempt_number = attempt_num  # type: ignore[attr-defined]
                continue
        call._harness_attempt_number = 1  # type: ignore[attr-defined]


def _harness_scenarios(
    calls: Sequence[CallExecution],
) -> dict[str, HostedHarnessScenario]:
    call_ids = [call.id for call in calls]
    if not call_ids:
        return {}
    scenarios: dict[str, HostedHarnessScenario] = {}
    # all_objects, as the sub-goal filter and facet joins do: a pruned
    # scenario still describes the calls it ran.
    # One row per call either way, so no ordering is needed.
    executions_qs = (
        HostedHarnessExecution.all_objects.filter(call_execution_id__in=call_ids)
        .order_by()
        .select_related("source_scenario")
    )
    if hasattr(executions_qs, "annotate"):
        executions_qs = executions_qs.annotate(
            job_attempt_number=F("job__current_attempt_number"),
        )
    executions = list(executions_qs)
    for execution in executions:
        call_key = str(execution.call_execution_id)
        scenarios[call_key] = execution.source_scenario
    _attach_harness_attempt_numbers(calls, executions)
    scenario_qs = HostedHarnessScenario.all_objects.filter(
        call_execution_id__in=call_ids
    )
    for scenario in scenario_qs.order_by():
        call_key = str(scenario.call_execution_id)
        scenarios.setdefault(call_key, scenario)
    # A pinned run shows its suite version's content, as its grouping does.
    keys = {}
    for call in calls:
        metadata = call_row_metadata(call)
        if isinstance(metadata, dict):
            keys[call.id] = metadata.get("harness_scenario_key")
    pinned = pinned_scenarios(
        calls, {call.id: scenarios.get(str(call.id)) for call in calls}, keys
    )
    return {
        str(call_id): pinned_scenario
        for call_id, pinned_scenario in pinned.items()
        if pinned_scenario is not None
    }


def call_scenario_name(
    call: CallExecution, harness_scenario: HostedHarnessScenario | None
) -> str:
    if harness_scenario is None:
        return call.scenario.name
    metadata = call_row_metadata(call)
    metadata = metadata if isinstance(metadata, dict) else {}
    return resolve_call_scenario_name(
        source_scenario_name=harness_scenario.name,
        call_scenario_name=call.scenario.name,
        call_scenario_type=call.scenario.scenario_type,
        call_scenario_dataset_id=call.scenario.dataset_id,
        has_harness_source=True,
        scenario_key=harness_scenario.scenario_key,
        suite_doc=getattr(harness_scenario, "_suite_doc", None)
        or metadata.get("row_data"),
        scenario_metadata=call.scenario.metadata,
        call_metadata=metadata,
    )


def call_scenario_names(calls: Sequence[CallExecution]) -> dict[str, str]:
    harness_scenarios = _harness_scenarios(calls)
    return {
        str(call.id): call_scenario_name(call, harness_scenarios.get(str(call.id)))
        for call in calls
    }


ROW_DIMENSION_COLUMNS = (
    "persona",
    "use_case",
    "goal",
    "outcome",
    "situation",
    "branch",
    "conversation_branch",
)


def _loaded_relation(instance: Any, name: str) -> Any:
    """``instance``'s already-loaded ``name`` relation, or None; never a query."""
    state = getattr(instance, "_state", None)
    fields_cache = getattr(state, "fields_cache", None)
    return fields_cache.get(name) if isinstance(fields_cache, dict) else None


def _row_dimensions(
    calls: list[CallExecution],
    extra_row_ids: set[str] | None = None,
    names: tuple[str, ...] = ROW_DIMENSION_COLUMNS,
    *,
    execution: TestExecution | None = None,
) -> dict[str, dict[str, Any]]:
    """Each row's dimension cells, scoped to live rows of ``execution``'s org when known."""
    row_ids: set[str] = set()
    for call in calls:
        metadata = call_row_metadata(call)
        if call.row_id or (isinstance(metadata, dict) and metadata.get("row_id")):
            row_ids.add(str(call.row_id or (metadata or {}).get("row_id")))
    row_ids |= extra_row_ids or set()
    if not row_ids:
        return {}
    dimensions: dict[str, dict[str, Any]] = defaultdict(dict)
    organization_id = None
    if execution is not None:
        organization_id = execution.run_test.organization_id
    elif calls:
        # Only relations already loaded are read; a plain row object (or an
        # unloaded relation) reads no organization and adds no query.
        first_te = _loaded_relation(calls[0], "test_execution")
        first_rt = _loaded_relation(first_te, "run_test")
        organization_id = getattr(first_rt, "organization_id", None)
    matching_cells = (
        org_cells(organization_id).filter(row_id__in=row_ids, column__name__in=names)
        if organization_id is not None
        else Cell.all_objects.filter(row_id__in=row_ids, column__name__in=names)
    )
    # Cell's default order, newest first: the oldest cell for a column wins.
    cells = matching_cells.order_by("-created_at").values_list(
        "row_id", "column__name", "value"
    )
    for row_id, column_name, value in cells:
        dimensions[str(row_id)][column_name] = value
    return dimensions


def call_scenario_sources(
    calls: list[CallExecution],
) -> tuple[dict[str, HostedHarnessScenario], dict[str, dict[str, Any]]]:
    """The harness scenario and dataset dimensions the row-level columns read."""
    harness_scenarios = _harness_scenarios(calls)
    dimensions = _row_dimensions(
        calls,
        {
            str(scenario.dataset_row_id)
            for scenario in harness_scenarios.values()
            if scenario.dataset_row_id
        },
    )
    return harness_scenarios, dimensions


class _RowSources(NamedTuple):
    metadata: dict[str, Any]
    row_data: dict[str, Any]
    row_dimensions: dict[str, Any]
    scenario_dimensions: dict[str, Any]
    scenario_metadata: dict[str, Any]
    harness_scenario: HostedHarnessScenario | None


def _row_sources(
    call: CallExecution,
    harness_scenarios: Mapping[str, HostedHarnessScenario],
    dimensions: dict[str, dict[str, Any]],
) -> _RowSources:
    metadata = call_row_metadata(call)
    metadata = metadata if isinstance(metadata, dict) else {}
    row_data = kept_template_row_data(metadata, call) or metadata.get("row_data")
    row_data = row_data if isinstance(row_data, dict) else {}
    row_id = str(call.row_id or metadata.get("row_id") or "")
    harness_scenario = harness_scenarios.get(str(call.id))
    return _RowSources(
        metadata=metadata,
        row_data=row_data,
        row_dimensions=dimensions.get(row_id, {}),
        scenario_dimensions=(
            dimensions.get(str(harness_scenario.dataset_row_id), {})
            if harness_scenario and harness_scenario.dataset_row_id
            else {}
        ),
        scenario_metadata=(
            call.scenario.metadata if isinstance(call.scenario.metadata, dict) else {}
        ),
        harness_scenario=harness_scenario,
    )


def row_level_columns(
    call: CallExecution,
    harness_scenarios: Mapping[str, HostedHarnessScenario],
    dimensions: dict[str, dict[str, Any]],
) -> dict[str, Any]:
    """A call row's scenario-level columns, as the run detail table shows them."""
    return _shared_columns(call, _row_sources(call, harness_scenarios, dimensions))


def _shared_columns(call: CallExecution, sources: _RowSources) -> dict[str, Any]:
    metadata, row_data, row_dimensions = (
        sources.metadata,
        sources.row_data,
        sources.row_dimensions,
    )
    persona_details = _persona_details(
        metadata.get("persona")
        or row_data.get("persona")
        or row_dimensions.get("persona")
        or sources.scenario_metadata.get("persona")
    )
    if metadata.get(STARTED_BY_KEY) == STARTED_BY_TASK:
        # A run the scenario's own task started has no person, whatever persona the row was provisioned with.
        persona_details = None
    scenario_name = call_scenario_name(call, sources.harness_scenario)
    goal = (
        getattr(call, "result_goal", None)
        or metadata.get("use_case")
        or metadata.get("goal")
        or row_data.get("use_case")
        or row_data.get("goal")
        or row_dimensions.get("use_case")
        or row_dimensions.get("goal")
        or sources.scenario_metadata.get("use_case")
        or sources.scenario_metadata.get("goal")
        or scenario_name
    )
    if is_detached_from_template_row(metadata, call):
        ideal_outcome = row_data.get("ideal_outcome") or row_data.get("outcome")
        situation = row_data.get("situation")
    else:
        ideal_outcome = (
            row_data.get("outcome")
            or sources.scenario_dimensions.get("outcome")
            or row_dimensions.get("outcome")
        )
        situation = (
            row_data.get("situation")
            or sources.scenario_dimensions.get("situation")
            or row_dimensions.get("situation")
        )
    return {
        "scenario": scenario_name,
        "scenario_details": str(situation) if situation else None,
        "goal": str(goal),
        "ideal_outcome": str(ideal_outcome) if ideal_outcome else None,
        "persona": persona_details.get("name") if persona_details else None,
        "persona_details": persona_details,
    }


def _resolve_row_attempt_number(
    db_attempt: int | None,
    receipt: Mapping[str, Any],
) -> int:
    if isinstance(db_attempt, int) and db_attempt > 1:
        return db_attempt
    raw_receipt_attempt = receipt.get("attempt_number")
    if (
        isinstance(raw_receipt_attempt, int)
        and not isinstance(raw_receipt_attempt, bool)
        and raw_receipt_attempt > 1
    ):
        return raw_receipt_attempt
    return max(1, db_attempt or 1)


def _authored_branches(
    execution: TestExecution, calls: list[CallExecution]
) -> dict[str, str]:
    scenarios = authored_scenarios_for_calls(
        execution.run_test_id, calls, test_execution_id=execution.id
    )
    return {
        str(call_id): scenario.branch if scenario is not None else ""
        for call_id, scenario in scenarios.items()
    }


def _eval_requirement(
    config: SimulateEvalConfig | None,
    specs: dict[str, EvalScoringSpec] | None,
    *,
    by_required: bool,
) -> dict[str, Any]:
    if config is None:
        return {"required": False, "optional": False, "pass_threshold": None}
    required = is_required(config)
    return {
        "required": required,
        "optional": by_required and not required,
        "pass_threshold": applied_pass_threshold(_scoring_spec(config, specs)),
    }


def eval_rows(
    call: CallExecution,
    live_eval_configs: dict[str, SimulateEvalConfig],
    specs: dict[str, EvalScoringSpec] | None = None,
    *,
    scoring: CallScoring | None = None,
    names: Mapping[str, str] | None = None,
) -> list[dict[str, Any]]:
    rows = []
    by_required = judged_by_required_evals(
        [eval_id for eval_id, one in live_eval_configs.items() if is_required(one)]
    )
    for eval_id, data in iter_live_eval_outputs(
        call.eval_outputs, set(live_eval_configs)
    ):
        if not isinstance(data, dict):
            continue
        value = data.get("output")
        measured = str(data.get("status") or "").strip().lower() not in {
            "pending",
            "skipped",
            "error",
        }
        config = live_eval_configs.get(str(eval_id))
        if config is not None:
            judgement = judge_stored_eval(data, _scoring_spec(config, specs))
            score = judgement.score
            verdict = (
                judgement.outcome == "passed"
                if judgement.outcome in {"passed", "failed"}
                else None
            )
        else:
            source = value.get("score") if isinstance(value, dict) else value
            numeric = _number(source) if measured else None
            verdict = _truth_value(data)
            score = numeric
            if verdict is not None:
                score = 1.0 if verdict else 0.0
            elif numeric is not None and numeric > 1:
                score = numeric / 100
        status = data.get("status") or "completed"
        reason = data.get("reason") or ""
        if scoring is not None:
            derived = scoring.evals.get(str(eval_id))
            status = derived.status if derived else normalize_eval_entry(data)
            if derived is not None and derived.reason is not None:
                reason = derived.reason
        subject = data.get("subject")
        worker = worker_subject_id(subject)
        row: dict[str, Any] = {
            "id": str(eval_id),
            "name": data.get("name") or (names or {}).get(str(eval_id)) or str(eval_id),
            "type": data.get("output_type") or "",
            "value": value,
            "score": round(score, 4) if score is not None else None,
            "passed": verdict,
            "reason": reason,
            "status": status,
            **_eval_requirement(
                config,
                specs,
                by_required=by_required and data.get("source") != "harness",
            ),
            "subject_kind": "worker" if worker is not None else "task",
        }
        if worker is not None:
            row["subject"] = str(subject)
            row["worker_id"] = worker
        rows.append(row)
    if scoring is not None:
        # An expected eval with nothing stored yet is shown as its own entry,
        # so a cell still being scored reads apart from one that has no data.
        for eval_id in scoring.missing:
            derived = scoring.evals[eval_id]
            rows.append(
                {
                    "id": eval_id,
                    "name": (names or {}).get(eval_id) or eval_id,
                    "type": "",
                    "value": None,
                    "score": None,
                    "passed": None,
                    "reason": derived.reason or "",
                    "status": derived.status,
                    **_eval_requirement(
                        live_eval_configs.get(eval_id), specs, by_required=by_required
                    ),
                    "subject_kind": "task",
                }
            )
    return rows


_LIVE_CALL_STATUSES = frozenset(
    {
        CallExecution.CallStatus.PENDING,
        CallExecution.CallStatus.REGISTERED,
        CallExecution.CallStatus.ONGOING,
        CallExecution.CallStatus.ANALYZING,
    }
)
_PENDING_RECEIPT_STATUSES = frozenset({"pending_grade", "pending_grading"})


def _sub_goal_verdict(result: str | None, *, pending: bool = False) -> SubGoalVerdict:
    if result in ("pass", SubGoalVerdict.PASSED):
        return SubGoalVerdict.PASSED
    if result in ("fail", SubGoalVerdict.FAILED):
        return SubGoalVerdict.FAILED
    if result == SubGoalVerdict.PENDING:
        return SubGoalVerdict.PENDING
    if result == SubGoalVerdict.SKIPPED or result in get_args(SubGoalUnscored):
        return SubGoalVerdict.SKIPPED
    return SubGoalVerdict.PENDING if pending else SubGoalVerdict.SKIPPED


def _cited_turn(item: Mapping[str, Any]) -> int | None:
    turn = item.get("cited_turn")
    if isinstance(turn, int) and not isinstance(turn, bool) and turn >= 1:
        return turn
    return None


SUB_GOAL_REASON_MAX_LENGTH = 500


def truncate_reason(
    reason: object, max_length: int = SUB_GOAL_REASON_MAX_LENGTH
) -> str:
    text = str(reason or "").strip()
    if len(text) <= max_length:
        return text
    return text[:max_length].rstrip()


def sub_goal_entries(
    raw_sub_goals: Iterable[object],
    worker_names: Mapping[str, str] | None = None,
    *,
    pending: bool = False,
) -> list[SubGoalEntry]:
    """The call's sub-goals as the results list them, each with its verdict and whose check it is; ``worker_names``
    names each worker by its contract id."""
    entries: list[SubGoalEntry] = []
    for item in raw_sub_goals:
        name = item.get("name") if isinstance(item, dict) else item
        if not name:
            continue
        result = sub_goal_result(item) if isinstance(item, dict) else None
        reason = truncate_reason(item.get("reason")) if isinstance(item, dict) else ""
        entry: SubGoalEntry = {
            "name": str(name),
            "passed": SUB_GOAL_PASSED.get(result),
            "verdict": _sub_goal_verdict(result, pending=pending),
            "subject_kind": "task",
            "display_name": str(name),
        }
        if isinstance(item, dict):
            if result in get_args(SubGoalUnscored):
                entry["result"] = cast(SubGoalUnscored, result)
                entry["reason"] = reason
            elif reason:
                entry["reason"] = reason
            if isinstance(item.get("evidence"), list):
                # What it was decided from: world_state, tool_calls, transcript, recording.
                entry["evidence"] = [str(one) for one in item["evidence"]]
            cited_turn = _cited_turn(item)
            if cited_turn is not None:
                entry["cited_turn"] = cited_turn
            if item.get("subject") not in (None, "task"):
                entry["subject"] = str(item["subject"])
            worker = worker_subject_id(item.get("subject"))
            if worker is not None:
                entry["subject_kind"] = "worker"
                entry["worker_id"] = worker
                entry["display_name"] = (
                    f"{name} ({(worker_names or {}).get(worker) or worker})"
                )
        entries.append(entry)
    return entries


def receipt_sub_goals(metadata: Mapping[str, object] | None) -> list[SubGoalEntry]:
    """The judged sub-goals a call's metadata holds, its receipt's first."""
    receipt = graded_call_receipt(metadata)
    receipt_goals = receipt.get("sub_goals") if isinstance(receipt, dict) else None
    if receipt_goals:
        raw = receipt_goals
    else:
        fallback = (metadata or {}).get("sub_goals")
        raw = (
            withheld_sub_goals(fallback)
            if isinstance(fallback, list) and is_harness_verdict_withheld(metadata)
            else fallback
        )
    return sub_goal_entries(
        raw if isinstance(raw, list) else [], recorded_worker_names(metadata)
    )


def receipt_sub_goal_names(metadata: Any) -> set[str]:
    receipt = (
        metadata.get("hosted_harness_receipt") if isinstance(metadata, dict) else None
    )
    sub_goals = receipt.get("sub_goals") if isinstance(receipt, dict) else None
    return {
        str(item["name"])
        for item in sub_goals or []
        if isinstance(item, dict) and item.get("name")
    }


# Each harness eval's first output, in call (created_at, id) then key order,
# with the receipt of the call it came from.
_FIRST_HARNESS_OUTPUTS_SQL = f"""
, first_outputs AS (
    SELECT DISTINCT ON (output.key)
        output.key, output.value, calls.created_at, calls.id, output.ordinality
    FROM calls
    CROSS JOIN LATERAL jsonb_each(
        CASE WHEN jsonb_typeof(calls.eval_outputs) = 'object'
        THEN calls.eval_outputs ELSE '{{}}'::jsonb END
    ) WITH ORDINALITY AS output(key, value, ordinality)
    WHERE jsonb_typeof(output.value) = 'object'
        AND output.value -> 'source' = '"harness"'::jsonb
    ORDER BY output.key, calls.created_at, calls.id, output.ordinality
)
SELECT
    first_outputs.key,
    first_outputs.value::text,
    (source_call.call_metadata -> 'hosted_harness_receipt')::text
FROM first_outputs
JOIN {CallExecution._meta.db_table} AS source_call
    ON source_call.id = first_outputs.id
ORDER BY first_outputs.created_at, first_outputs.id, first_outputs.ordinality
"""


def _harness_columns(execution: TestExecution) -> list[dict[str, str]]:
    """The run's harness-native columns, in first-seen order."""
    # The catalog is execution-wide so columns never vary by page or filter.
    # Oldest call first: saving a call must not reorder the columns, so a
    # cached scan and a fresh one always agree.
    alias = router.db_for_read(CallExecution)
    calls_sql, params = (
        CallExecution.objects.using(alias)
        .filter(test_execution=execution)
        .order_by()
        .values("id", "created_at", "eval_outputs")
        .query.get_compiler(using=alias)
        .as_sql()
    )
    with connections[alias].cursor() as cursor:
        cursor.execute(
            f"WITH calls AS ({calls_sql}){_FIRST_HARNESS_OUTPUTS_SQL}", params
        )
        found = cursor.fetchall()
    columns = []
    for eval_id, data, receipt in found:
        parsed = json.loads(data)
        name = str(parsed.get("name") or eval_id)
        sub_goal_names = receipt_sub_goal_names(
            {"hosted_harness_receipt": json.loads(receipt) if receipt else None}
        )
        column: dict[str, str] = {
            "id": eval_id,
            "name": name,
            "kind": "sub_goal" if name in sub_goal_names else "evaluation",
        }
        subject = parsed.get("subject")
        worker = worker_subject_id(subject)
        if worker is not None:
            column["subject_kind"] = "worker"
            column["subject"] = str(subject)
            column["worker_id"] = worker
        columns.append(column)
    return columns


def harness_columns_cache_key(execution: TestExecution) -> str | None:
    """Where a completed run's harness-native columns are cached."""
    if execution.status != TestExecution.ExecutionStatus.COMPLETED:
        return None
    version = execution.completed_at or execution.updated_at
    return f"simulate:v3:harness-eval-columns:v3:{execution.id}:{version.timestamp()}"


def build_evaluation_catalog(
    execution: TestExecution,
    *,
    configs: list[Any] | None = None,
    cached_columns: Any = None,
    live_evals: LiveEvals | None = None,
) -> tuple[list[dict[str, str]], set[str]]:
    """Return stable configured and harness-native columns for an execution.

    A caller of many runs passes the run test's ``configs`` and the run's
    ``cached_columns`` entry, read once for all of them. ``live_evals``, when
    given, supplies the configured columns, so they match the configs the
    caller scores with.
    """
    # Configs can change after a run completes, so they must always be read
    # fresh; only the harness-native scan below is safe to cache.
    if configs is None:
        configs = (
            [
                {"id": live.config.id, "name": live.config.name}
                for live in live_evals.values()
            ]
            if live_evals is not None
            else list(
                SimulateEvalConfig.objects.filter(
                    run_test=execution.run_test, deleted=False
                ).values("id", "name")
            )
        )
    configured_columns = [
        {"id": str(config["id"]), "name": str(config["name"]), "kind": "evaluation"}
        for config in configs
    ]
    live_eval_ids = {column["id"] for column in configured_columns}

    harness_columns = None
    harness_cache_key = harness_columns_cache_key(execution)
    if harness_cache_key:
        harness_columns = (
            cache.get(harness_cache_key) if cached_columns is None else cached_columns
        )
        # Treat any non-list value as a miss so a key collision can never
        # crash the table.
        if not isinstance(harness_columns, list):
            harness_columns = None

    if harness_columns is None:
        # Cache every harness column, including ones a config covers today:
        # that config may be deleted later and must not leave a gap.
        harness_columns = _harness_columns(execution)
        if harness_cache_key:
            cache.set(harness_cache_key, harness_columns, timeout=60 * 60)

    known = set(live_eval_ids)
    columns = list(configured_columns)
    for column in harness_columns:
        if column["id"] in known:
            continue
        columns.append(column)
        known.add(column["id"])
    return columns, live_eval_ids


# A receipt failure's typed fields, which a reader can have without its message.
_FAILURE_CODE = re.compile(r"[a-z][a-z0-9_]{0,63}")


def _failure_fields(receipt: Mapping[str, Any]) -> dict[str, str | None]:
    failure = receipt.get("failure")
    failure = failure if isinstance(failure, Mapping) else {}
    domain, code = failure_domain_of(failure), failure.get("code")
    return {
        "failure_domain": domain if domain in HARNESS_FAILURE_DOMAINS else None,
        "failure_code": (
            code if isinstance(code, str) and _FAILURE_CODE.fullmatch(code) else None
        ),
    }


# What each reason an actor did not reach the agent means, as the reader of a run reads it.
_ACTOR_MISSING_WHY = {
    "not_triggered": "never came in",
    "not_delivered": "came in but never spoke",
    "not_listed": "is not an actor in this environment",
    "no_world_door": "could not act: this agent's tools run where no actor can act",
    "no_private_token": "could not act in the world",
}
_SCENARIO_FAILURE_PREFIX = "inconclusive: scenario problem, not the agent's: "
# A call the run was stopped before it finished, counted as cancelled.
_STOPPED = "Stopped before it finished: the run was cancelled"


def _scenario_failure_reason(receipt: Mapping[str, Any]) -> str | None:
    """Why a call held as the scenario's problem (an actor that never reached the agent, worker limits the sealed
    world could not enforce) is inconclusive, in the reader's words; None for any other failure, whose message is
    not written for the reader."""
    failure = receipt.get("failure")
    if (
        not isinstance(failure, Mapping)
        or failure.get("code") not in SCENARIO_FAILURE_CODES
    ):
        return None
    message = str(failure.get("message") or "")
    detail = message.removeprefix(_SCENARIO_FAILURE_PREFIX)
    if failure.get("code") == "actor_missing":
        detail = re.sub(
            r"\((\w+)(?::\s*([^)]*))?\)",
            lambda found: "({}{})".format(
                _ACTOR_MISSING_WHY.get(
                    found.group(1), found.group(1).replace("_", " ")
                ),
                f": {found.group(2)}" if found.group(2) else "",
            ),
            detail,
        )
    return (
        f"Inconclusive, a problem of the scenario, not the agent: {detail}"
        if detail
        else ("Inconclusive, a problem of the scenario, not the agent")
    )


# The unscored sub-goal results a call with no score counts, in order, each with its words.
_UNSCORED_RESULTS = (
    ("not_applicable", "not applicable"),
    ("inconclusive", "inconclusive"),
    ("unmeasured", "not measured"),
)


def _unscored_reason(
    outcome: str, sub_goal_results: Sequence[SubGoalEntry]
) -> str | None:
    """What a call with no pass or fail has instead, counted by sub-goal result: "2 not applicable, 1 inconclusive";
    None for any other outcome, or when no sub-goal says."""
    if outcome != "no_score":
        return None
    counts = [
        (sum(1 for goal in sub_goal_results if goal.get("result") == result), words)
        for result, words in _UNSCORED_RESULTS
    ]
    return ", ".join(f"{count} {words}" for count, words in counts if count) or None


# Failures whose message the harness writes for the reader of a run, shown as it is.
_READER_FAILURES = frozenset({"duplicate_commit", "evidence_unmeasured"})

# Failures with platform-owned reader copy, taking precedence over raw receipt text.
_FIXED_FAILURE_REASONS: Mapping[str, str] = {
    "voice_dispatch_unacknowledged": (
        "Your LiveKit agent never picked up the call. Each test call goes to the "
        "worker named in LIVEKIT_AGENT_NAME. Check that your worker starts without "
        "errors and doesn't set its own agent_name."
    ),
}


def _grading_failure_reason(receipt: Mapping[str, Any]) -> str | None:
    """User-facing reason when a scenario's sub-goal check is broken."""
    return format_check_broken_message(receipt.get("failure"))


def _reader_failure_reason(receipt: Mapping[str, Any]) -> str | None:
    """A failure with fixed reader copy, or one the harness explains in the reader's words
    (the agent repeated a write after its answer was lost and the world committed it twice);
    None for any other failure."""
    failure = receipt.get("failure")
    if not isinstance(failure, Mapping):
        return None
    code = failure.get("code")
    if code == EGRESS_BLOCKED:
        return egress_blocked_message(blocked_hosts_from(failure))
    if isinstance(code, str) and code in REGISTRY_TRIAL_FAILURES:
        from simulate.services.harness_failure_attribution import receipt_failure_copy

        return receipt_failure_copy(code)
    if isinstance(code, str) and code in _FIXED_FAILURE_REASONS:
        return _FIXED_FAILURE_REASONS[code]
    if code not in _READER_FAILURES:
        return None
    message = str(failure.get("message") or "").strip()
    return message or None


_ERROR_CODE_PREFIX = re.compile(r"^(?:[a-z][a-z0-9_]*:(?:\s+|$))+")


def _concurrency_limit_reason(call: CallExecution) -> str | None:
    """User-facing reason when a call failed due to a provider concurrency limit."""
    if is_concurrency_limit_failure(
        getattr(call, "ended_reason", None), getattr(call, "error_message", None)
    ):
        return CONCURRENCY_LIMIT_REASON
    return None


def _errored_reason(outcome: str, error_message: str | None) -> str | None:
    """Why a call ended in error, from the message it recorded without its leading
    codes; None for any other outcome."""
    if outcome != "error":
        return None
    reason = _ERROR_CODE_PREFIX.sub("", (error_message or "").strip()).strip()
    return reason[:1].upper() + reason[1:] or None


def _cut_off_reason(
    execution: TestExecution,
    call: CallExecution,
    harness_scenario: HostedHarnessScenario | None,
    receipt: Mapping[str, Any],
) -> str | None:
    """What a run that ended as a whole said on a call it cut off: the run's own reason,
    or the sentence on a harness call that got no receipt (a failed re-run clears the
    run's). Any other ``ended_reason`` is a provider's code. Raw text, which runs kept
    before public sentences, is not shown."""
    from simulate.services.harness_failure_attribution import sanitize_public_text

    reason = (call.ended_reason or "").strip()
    if not reason or "\n" in reason:
        return None
    if call.ended_reason != execution.error_reason and (
        harness_scenario is None or receipt or " " not in reason
    ):
        return None
    return reason if sanitize_public_text(reason, limit=0) == reason else None


def _background_noise_fields(
    call: CallExecution, harness_scenario: HostedHarnessScenario | None
) -> dict[str, Any]:
    """Return ``background_noise``, ``background_noise_label``, and
    ``background_noise_on`` for one call row."""
    if (
        call.simulation_call_type == CallExecution.SimulationCallType.TEXT
        or harness_scenario is None
    ):
        return {
            "background_noise": None,
            "background_noise_label": None,
            "background_noise_on": None,
        }
    raw = str(getattr(harness_scenario, "background_noise", "") or "").strip()
    if not raw:
        return {
            "background_noise": None,
            "background_noise_label": None,
            "background_noise_on": None,
        }
    normalized_key = " ".join(raw.lower().replace("_", " ").split())
    label = NOISE_LABELS.get(normalized_key) or level_label(raw)
    return {
        "background_noise": raw,
        "background_noise_label": label or None,
        "background_noise_on": normalized_key != "quiet line",
    }


def build_call_rows(
    execution: TestExecution,
    calls: list[CallExecution] | None = None,
    columns: list[dict[str, str]] | None = None,
    live_eval_ids: set[str] | None = None,
    live_evals: LiveEvals | None = None,
    *,
    runnable_ids: set[str] | None = None,
    now: datetime | None = None,
    scenario_sources: (
        tuple[dict[str, HostedHarnessScenario], dict[str, dict[str, Any]]] | None
    ) = None,
) -> tuple[list[dict[str, Any]], list[dict[str, str]]]:
    """``scenario_sources``: ``call_scenario_sources`` read over these calls or more."""
    if calls is None:
        calls = list(
            CallExecution.objects.filter(test_execution=execution)
            .annotate(result_provider=call_agent_provider_expression())
            .select_related("scenario", "test_execution__agent_definition")
            .order_by("-updated_at")
        )
    if columns is None or live_eval_ids is None:
        catalog, catalog_live_ids = build_evaluation_catalog(execution)
        columns = catalog if columns is None else columns
        live_eval_ids = catalog_live_ids if live_eval_ids is None else live_eval_ids
    if runnable_ids is None:
        runnable_ids = set(runnable_eval_config_ids(execution.run_test_id))
    if now is None:
        now = timezone.now()
    names = {column["id"]: column["name"] for column in columns}
    specs: dict[str, EvalScoringSpec] = {}
    if live_evals is None:
        live_eval_configs = {
            str(config.id): config
            for config in SimulateEvalConfig.objects.filter(
                id__in=live_eval_ids, deleted=False
            ).select_related("eval_template")
        }
    else:
        live_eval_configs = {
            eval_id: live.config
            for eval_id, live in live_evals.items()
            if eval_id in live_eval_ids
        }
        specs = {eval_id: live_evals[eval_id].spec for eval_id in live_eval_configs}
    harness_scenarios, dimensions = scenario_sources or call_scenario_sources(calls)
    authored_branches = _authored_branches(execution, calls)
    rows = []
    harness_columns: dict[str, dict[str, str]] = {}
    for call in calls:
        sources = _row_sources(call, harness_scenarios, dimensions)
        metadata, row_data, row_dimensions = (
            sources.metadata,
            sources.row_data,
            sources.row_dimensions,
        )
        harness_scenario = harness_scenarios.get(str(call.id))
        shared = _shared_columns(call, sources)
        silent_agent = is_harness_verdict_withheld(metadata)
        receipt = graded_call_receipt(metadata)
        receipt = receipt if isinstance(receipt, dict) else {}
        fallback_sub_goals = metadata.get("sub_goals")
        if isinstance(fallback_sub_goals, list) and silent_agent:
            fallback_sub_goals = withheld_sub_goals(fallback_sub_goals)
        raw_sub_goals = (
            receipt.get("sub_goals")
            or fallback_sub_goals
            or (harness_scenario.sub_goals if harness_scenario else None)
            or []
        )
        sub_goals_pending = (
            call.status in _LIVE_CALL_STATUSES
            or receipt.get("status") in _PENDING_RECEIPT_STATUSES
        )
        sub_goal_results = sub_goal_entries(
            raw_sub_goals,
            recorded_worker_names(metadata),
            pending=sub_goals_pending,
        )
        conversation_branch = (
            authored_branches.get(str(call.id))
            or metadata.get("conversation_branch")
            or row_data.get("conversation_branch")
            or row_data.get("branch")
            or row_dimensions.get("conversation_branch")
            or row_dimensions.get("branch")
            or sources.scenario_metadata.get("conversation_branch")
        )
        metrics = call.conversation_metrics_data or {}
        tokens = _number(metrics.get("total_tokens"))
        latency = _number(call.avg_agent_latency_ms)
        if latency is None:
            latency = _number(metrics.get("avg_latency_ms"))
        turn_count = _number(metrics.get("turn_count"))
        if turn_count is None:
            turn_count = _number(metrics.get("bot_message_count"))
        scoring = derive_call_scoring(
            scoring_input_from_call(call, metadata=call_row_metadata(call)),
            visible_ids=live_eval_ids,
            runnable_ids=runnable_ids,
            run_status=execution.status,
            now=now,
        )
        evaluations = eval_rows(
            call, live_eval_configs, specs, scoring=scoring, names=names
        )
        receipt_sub_goals = receipt_sub_goal_names(metadata)
        task_sub_goals_by_name = {
            goal["name"]: goal
            for goal in sub_goal_results
            if goal["subject_kind"] == "task"
        }
        worker_sub_goals_by_key = {
            (goal.get("worker_id"), goal["name"]): goal
            for goal in sub_goal_results
            if goal["subject_kind"] == "worker"
        }
        outcome = call_outcome(call, live_eval_configs, specs)
        stored_evals = call.eval_outputs if isinstance(call.eval_outputs, dict) else {}
        for evaluation in evaluations:
            is_worker_eval = evaluation["subject_kind"] == "worker"
            is_sub_goal = evaluation["name"] in receipt_sub_goals
            if is_sub_goal:
                matched_goal = (
                    worker_sub_goals_by_key.get(
                        (evaluation.get("worker_id"), evaluation["name"])
                    )
                    if is_worker_eval
                    else task_sub_goals_by_name.get(evaluation["name"])
                )
                if matched_goal is not None:
                    if not matched_goal.get("reason") and evaluation["reason"]:
                        matched_goal["reason"] = truncate_reason(evaluation["reason"])
                    evaluation["reason"] = ""
            harness_column: dict[str, str] = {
                "id": evaluation["id"],
                "name": evaluation["name"],
                "kind": "sub_goal" if is_sub_goal else "evaluation",
            }
            if is_worker_eval:
                harness_column["subject_kind"] = "worker"
                if evaluation.get("subject"):
                    harness_column["subject"] = str(evaluation["subject"])
                if evaluation.get("worker_id"):
                    harness_column["worker_id"] = str(evaluation["worker_id"])
            harness_columns[evaluation["id"]] = harness_column
        rows.append(
            {
                "id": str(call.id),
                "scenario": shared["scenario"],
                "scenario_details": shared["scenario_details"],
                "goal": shared["goal"],
                "ideal_outcome": shared["ideal_outcome"],
                "conversation_branch": (
                    str(conversation_branch) if conversation_branch else None
                ),
                "persona": shared["persona"],
                "persona_attribution": metadata.get("persona_attribution"),
                "persona_details": shared["persona_details"],
                # TODO: drop once clients read sub_goal_results.
                "sub_goals": [goal["name"] for goal in sub_goal_results],
                "sub_goal_results": sub_goal_results,
                "outcome": outcome,
                "required_evals_failed": [
                    evaluation["name"]
                    for evaluation in evaluations
                    if evaluation["required"]
                    and _eval_outcome(
                        stored_evals.get(evaluation["id"]),
                        live_eval_configs[evaluation["id"]],
                        specs,
                    )
                    in ("failed", "error")
                ],
                "execution_status": call.status,
                "harness_outcome_status": (
                    None
                    if silent_agent
                    and str(metadata.get("harness_outcome_status") or "").lower()
                    in HARNESS_PASSED
                    else metadata.get("harness_outcome_status")
                ),
                # Why it was skipped, when the harness gave a reason; why an actor's call is inconclusive; a stopped call.
                "outcome_reason": receipt.get("reason")
                or _scenario_failure_reason(receipt)
                or _grading_failure_reason(receipt)
                or _reader_failure_reason(receipt)
                or (
                    _STOPPED
                    if call.status == CallExecution.CallStatus.CANCELLED
                    else None
                )
                or _concurrency_limit_reason(call)
                or _errored_reason(outcome, call.error_message)
                or (
                    _cut_off_reason(execution, call, harness_scenario, receipt)
                    if outcome == "error"
                    else None
                )
                or (
                    SILENT_AGENT_SKIP_REASON
                    if silent_agent and outcome != "failed"
                    else None
                )
                or _unscored_reason(outcome, sub_goal_results),
                "source_scenario_key": metadata.get("harness_scenario_key"),
                "trial_index": metadata.get("harness_trial_index"),
                "attempt_number": _resolve_row_attempt_number(
                    getattr(call, "_harness_attempt_number", None), receipt
                ),
                "modality": call.simulation_call_type,
                **_background_noise_fields(call, harness_scenario),
                "provider": call_agent_provider(call),
                "started_at": call.started_at,
                "completed_at": call.completed_at,
                "duration_seconds": call.duration_seconds,
                "latency_ms": latency,
                "avg_stop_time_after_interruption": (
                    call.avg_stop_time_after_interruption_ms
                ),
                "ai_interruption_count": call.ai_interruption_count,
                "turn_count": int(turn_count) if turn_count is not None else None,
                "tokens": int(tokens) if tokens is not None else None,
                "cost_cents": call.customer_cost_cents,
                "cost_breakdown_cents": {
                    "stt": call.stt_cost_cents,
                    "llm": call.llm_cost_cents,
                    "tts": call.tts_cost_cents,
                    "storage": call.storage_cost_cents,
                    "customer": call.customer_cost_cents,
                },
                "csat": _csat_score(metrics),
                "ended_reason": call.ended_reason,
                "error_message": call.error_message,
                **_failure_fields(receipt),
                "evaluations": evaluations,
                "scoring_status": scoring.status,
                "csat_status": scoring.csat_status,
                "csat_reason": scoring.csat_reason,
            }
        )
    columns = list(columns)
    known = {column["id"] for column in columns}
    columns.extend(
        column for eval_id, column in harness_columns.items() if eval_id not in known
    )
    return rows, columns

from collections.abc import Iterable
from contextvars import ContextVar
from datetime import timedelta
from typing import Any

import structlog
from django.db.models import Q, QuerySet
from django.utils import timezone

from evaluations.run_settings import run_settings
from tfc.ee_stub import _ee_stub

try:
    from ee.agenthub.fix_your_agent.simulation_analysis_agent import (
        SimulationAnalysisAgent,
    )
except ImportError:
    SimulationAnalysisAgent = _ee_stub("SimulationAnalysisAgent")

from model_hub.models.develop_dataset import Cell, Row
from simulate.models import (
    AgentDefinition,
    AgentOptimiser,
    AgentOptimiserRun,
    CallExecution,
    CallTranscript,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.services.run_results_v3_scoring import live_eval_specs
from simulate.utils.eval_explaination_summary import (
    _get_eval_configs,
)
from simulate.utils.recording_visibility import (
    _bounded_lookup,
    prime_recordings_kept,
    run_test_recordings_kept,
    without_urls,
)
from simulate.utils.test_execution import calculate_aggregate_metrics

logger = structlog.get_logger(__name__)

_ANALYSIS_CALL_CHUNK_SIZE = 200
_ANALYSIS_CALL_ONLY_FIELDS: tuple[str, ...] = (
    "id",
    "status",
    "error_message",
    "ended_reason",
    "call_metadata",
    "simulation_call_type",
    "customer_latency_metrics",
    "customer_cost_breakdown",
    "customer_cost_cents",
    "avg_agent_latency_ms",
    "response_time_ms",
    "ai_interruption_count",
    "user_interruption_count",
    "talk_ratio",
    "overall_score",
    "tool_outputs",
    "conversation_metrics_data",
    "eval_outputs",
)
_RAISE_ON_PREPARE_ERROR: ContextVar[bool] = ContextVar(
    "_raise_on_prepare_error", default=False
)


def _resolve_simulation_type(
    test_execution: TestExecution, scenarios: list[dict] | None
) -> str:
    """
    Resolve simulation modality for downstream analysis branching.

    Preference order:
    1) Scenario payload (derived from call executions)
    2) Selected AgentVersion snapshot
    3) AgentDefinition agent_type
    """
    scenarios = scenarios or []
    scenario_types = {
        str(s.get("simulation_type") or "").strip().lower()
        for s in scenarios
        if isinstance(s, dict)
    }
    scenario_types.discard("")
    if scenario_types:
        logger.debug(
            "sim_analysis_type_candidates",
            test_execution_id=str(getattr(test_execution, "id", "")),
            scenario_types=sorted(scenario_types),
        )
        if scenario_types.issubset({"text", "chat"}):
            return "text"
        if "voice" in scenario_types:
            return "voice"

    run_test = getattr(test_execution, "run_test", None)
    agent_type = ""

    agent_version = getattr(run_test, "agent_version", None) if run_test else None
    version_snapshot = (
        getattr(agent_version, "configuration_snapshot", None)
        if agent_version
        else None
    )
    if isinstance(version_snapshot, dict):
        agent_type = str(
            version_snapshot.get("agent_type")
            or version_snapshot.get("agentType")
            or ""
        )

    if not agent_type and run_test and getattr(run_test, "agent_definition", None):
        agent_type = str(getattr(run_test.agent_definition, "agent_type", "") or "")

    normalized = agent_type.strip().lower()
    if normalized in {"text", "chat"}:
        return "text"
    return "voice"


def _build_chat_aggregate_metrics(
    call_executions: Iterable[Any] | QuerySet[Any, Any],
) -> dict[str, float]:
    """
    Build chat aggregate metrics from per-call conversation metrics.

    Expects per-call metrics in ``CallExecution.conversation_metrics_data``.
    Produces averages using an ``agg_`` prefix (e.g., ``avg_latency_ms`` -> ``agg_avg_latency_ms``).
    """
    sums: dict[str, float] = {}
    counts: dict[str, int] = {}
    considered_calls = 0

    chat_iter = (
        call_executions.only(
            "simulation_call_type", "conversation_metrics_data"
        ).iterator(chunk_size=_ANALYSIS_CALL_CHUNK_SIZE)
        if isinstance(call_executions, QuerySet)
        else call_executions
    )

    for call in chat_iter:
        if str(getattr(call, "simulation_call_type", "") or "").strip().lower() not in {
            "text",
            "chat",
        }:
            continue
        considered_calls += 1

        chat_metrics = getattr(call, "conversation_metrics_data", None)
        if not isinstance(chat_metrics, dict):
            continue

        for k, v in chat_metrics.items():
            if not isinstance(v, (int, float)):
                continue
            key = str(k)
            sums[key] = sums.get(key, 0.0) + float(v)
            counts[key] = counts.get(key, 0) + 1

    averages: dict[str, float] = {}
    for key, total in sums.items():
        count = counts.get(key) or 0
        if count <= 0:
            continue
        value = total / count

        # Keep aggregate values compact and stable for prompt blocks.
        if key in {"total_tokens", "input_tokens", "output_tokens", "avg_latency_ms"}:
            value = float(round(value))
        elif key in {"turn_count", "csat_score"}:
            value = float(round(value, 1))
        else:
            value = float(round(value, 2))

        averages[f"agg_{key}"] = value

    logger.info(
        "sim_analysis_chat_agg_built",
        considered_calls=considered_calls,
        aggregate_metric_count=len(averages),
    )
    return averages


def _build_fix_your_agent_eval_templates(
    eval_configs: list,
) -> tuple[list[dict], set[str], dict[str, str]]:
    """
    Build a deduplicated eval template list (unique by eval_template_id) for
    simulation analysis, plus the mappings needed to enrich scenario eval outputs.

    Returns:
      - eval_templates: list[dict] (unique by eval_template_id)
      - allowed_eval_config_ids: set[str]
      - eval_config_id_to_template_id: dict[str, str]
    """
    eval_templates_by_id: dict[str, dict] = {}
    allowed_eval_config_ids: set[str] = set()
    eval_config_id_to_template_id: dict[str, str] = {}

    for eval_config in eval_configs or []:
        if not getattr(eval_config, "eval_template", None):
            continue

        eval_config_id = str(eval_config.id)
        allowed_eval_config_ids.add(eval_config_id)
        eval_template = eval_config.eval_template
        eval_template_id = str(eval_template.id)
        eval_config_id_to_template_id[eval_config_id] = eval_template_id
        eval_template_config = eval_template.config or {}

        eval_template_output = (
            eval_template_config.get("output")
            if isinstance(eval_template_config, dict)
            else None
        )
        allowed_choices = None
        raw_choices = getattr(eval_template, "choices", None)
        if isinstance(raw_choices, list):
            allowed_choices = [
                str(c)
                for c in raw_choices
                if isinstance(c, (str, int, float)) and str(c).strip()
            ]

        multi_choice = None
        raw_multi_choice = getattr(eval_template, "multi_choice", None)
        if isinstance(raw_multi_choice, bool):
            multi_choice = raw_multi_choice

        # Optional score hints for "score" evals.
        failure_threshold = None
        score_range_hint = None

        if isinstance(eval_template_config, dict) and eval_template_output == "score":
            # Platform norm: score outputs are 0..1 inclusive.
            score_range_hint = {"min": 0.0, "max": 1.0}

            cfg_block = eval_template_config.get("config")
            if isinstance(cfg_block, dict):
                raw_failure_threshold = cfg_block.get("failure_threshold")
                if isinstance(raw_failure_threshold, (int, float)):
                    failure_threshold = float(raw_failure_threshold)

            if failure_threshold is None:
                failure_threshold = 0.5

        if eval_template_id not in eval_templates_by_id:
            eval_templates_by_id[eval_template_id] = {
                "eval_id": eval_template_id,
                "name": (
                    str(eval_template.name)
                    if getattr(eval_template, "name", None)
                    else eval_template_id
                ),
                "output_type": eval_template_output or "",
                "criteria": str(getattr(eval_template, "criteria", "") or ""),
                "failure_threshold": failure_threshold,
                "score_range_hint": score_range_hint,
                "choices": allowed_choices,
                "multi_choice": multi_choice,
            }

    return (
        list(eval_templates_by_id.values()),
        allowed_eval_config_ids,
        eval_config_id_to_template_id,
    )


def _analysis_readable_call_filter() -> Q:
    """Match terminal calls that carry analyzable results.

    Includes completed and failed calls plus cancelled calls that connected
    (reusing Debug failures' ``CONNECTED`` rule so never-connected cancels with
    zero duration and null scores are excluded).
    """
    from simulate.selectors.debug_failures import CONNECTED

    return Q(
        status__in=(
            CallExecution.CallStatus.COMPLETED,
            CallExecution.CallStatus.FAILED,
        )
    ) | (Q(status=CallExecution.CallStatus.CANCELLED) & CONNECTED)


def prepare_simulation_analysis_input(test_execution_id: str) -> dict | None:
    """
    Prepare input data for simulation analysis agent.

    This function gathers all required data for the agent optimiser run:
    - Call execution metrics
    - Aggregate metrics
    - Scenario data
    - Cluster dictionary for eval explanations

    Args:
        test_execution_id: UUID of the test execution

    Returns:
        dict: Input data ready to be stored in AgentOptimiserRun.input_data
        Format: {
            "test_execution_id": str,
            "scenarios": list[dict],
            "aggregate_metrics": dict,
            "cluster_dict_by_eval": dict,
            "metadata": dict
        }
        Returns None if no valid data can be prepared

    Raises:
        TestExecution.DoesNotExist: If test execution not found
    """
    try:
        logger.info("sim_analysis_input_start", test_execution_id=test_execution_id)
        test_execution = TestExecution.objects.get(id=test_execution_id)

        call_executions = CallExecution.objects.filter(
            _analysis_readable_call_filter(),
            test_execution=test_execution,
        )

        call_count = call_executions.count()

        if call_count == 0:
            logger.warning(
                "sim_analysis_input_no_calls",
                test_execution_id=test_execution_id,
            )
            return None

        # Collect deduplicated eval templates once (avoid repeating per scenario).
        eval_configs = _get_eval_configs(test_execution.run_test)
        (
            eval_templates_list,
            allowed_eval_config_ids,
            eval_config_id_to_template_id,
        ) = _build_fix_your_agent_eval_templates(eval_configs)
        allowed_eval_template_ids = {
            str(t.get("eval_id"))
            for t in (eval_templates_list or [])
            if isinstance(t, dict) and t.get("eval_id")
        }

        if not eval_templates_list:
            logger.warning(
                "sim_analysis_no_eval_templates",
                test_execution_id=test_execution_id,
            )

        if not allowed_eval_config_ids:
            logger.warning(
                "sim_analysis_no_eval_configs",
                test_execution_id=test_execution_id,
            )

        logger.info(
            "sim_analysis_input_eval_templates",
            test_execution_id=test_execution_id,
            eval_template_count=len(eval_templates_list or []),
            eval_config_count=len(allowed_eval_config_ids),
        )

        projected_calls = (
            call_executions.only(*_ANALYSIS_CALL_ONLY_FIELDS)
            if isinstance(call_executions, QuerySet)
            else call_executions
        )
        # Construct scenarios
        scenarios = construct_scenarios_from_calls(
            projected_calls,
            allowed_eval_config_ids=allowed_eval_config_ids,
            eval_config_id_to_template_id=eval_config_id_to_template_id,
            allowed_eval_template_ids=allowed_eval_template_ids,
        )
        # Calculate aggregate metrics
        aggregate_metrics = calculate_aggregate_metrics(
            call_executions, live_evals=live_eval_specs(test_execution.run_test_id)
        )

        simulation_type = _resolve_simulation_type(test_execution, scenarios)
        logger.info(
            "sim_analysis_input_type_resolved",
            test_execution_id=test_execution_id,
            simulation_type=simulation_type,
            scenario_count=len(scenarios),
            call_count=call_count,
        )
        if simulation_type in {"text", "chat"}:
            chat_aggregate = _build_chat_aggregate_metrics(call_executions)
            if isinstance(aggregate_metrics, dict):
                # Attach chat aggregates under a dedicated key so voice metrics remain unchanged.
                aggregate_metrics["chat"] = chat_aggregate

        if not scenarios:
            logger.warning(
                f"No scenarios constructed for test execution {test_execution_id}"
            )
            return None

        # The summary is resolved by the queued optimiser job when it starts,
        # from the run as it is then: a current one is used, and a missing or
        # out-of-date one is made first. No model runs while preparing, which
        # happens inside a web request.
        input_data = {
            "test_execution_id": test_execution_id,
            "scenarios": scenarios,
            "aggregate_metrics": aggregate_metrics,
            "cluster_dict_by_eval": None,
            # Global, deduplicated eval templates/metadata (avoid repeating per scenario).
            "eval_templates": eval_templates_list,
            "metadata": {
                "call_count": call_count,
                "scenario_count": len(scenarios),
                "run_test_id": str(test_execution.run_test.id),
                "run_test_name": test_execution.run_test.name,
                # Deterministic top-level modality selection used to branch voice vs chat behavior.
                "simulation_type": simulation_type,
            },
        }

        logger.info(
            "sim_analysis_input_done",
            test_execution_id=test_execution_id,
            simulation_type=simulation_type,
            scenario_count=len(scenarios),
            call_count=call_count,
            eval_explanation_summary_status=test_execution.eval_explanation_summary_status,
        )
        return input_data

    except Exception as e:  # noqa: BLE001 - any failure leaves no input
        logger.error(
            "sim_analysis_input_failed",
            test_execution_id=test_execution_id,
            error_type=type(e).__name__,
        )
        if _RAISE_ON_PREPARE_ERROR.get():
            raise
        return None


def construct_scenarios_from_calls(
    call_executions,
    allowed_eval_config_ids: set[str] | None = None,
    eval_config_id_to_template_id: dict[str, str] | None = None,
    allowed_eval_template_ids: set[str] | None = None,
) -> list[dict]:
    """
    Construct scenario payloads from call execution data.

    Args:
        call_executions: QuerySet of CallExecution objects

    Returns:
        list: List of scenario dictionaries with metrics and metadata
    """
    scenarios = []

    try:
        call_iter = (
            call_executions.iterator(chunk_size=_ANALYSIS_CALL_CHUNK_SIZE)
            if isinstance(call_executions, QuerySet)
            else call_executions
        )
        for call in call_iter:
            branch = call.call_metadata.get(
                "conversation_branch"
            ) or call.call_metadata.get("row_data", {}).get(
                "conversation_branch", "Unknown"
            )

            raw_status = getattr(call, "status", None)
            call_status = raw_status if isinstance(raw_status, str) else ""
            scenario_data = {
                # Include `call_execution_id` so downstream analysis can reference
                # specific calls when reporting issues.
                "call_execution_id": str(call.id),
                "status": call_status,
                "simulation_type": str(
                    getattr(call, "simulation_call_type", "") or "voice"
                ).lower(),
                "metrics": {
                    "customer_latency_metrics": call.customer_latency_metrics or {},
                    "customer_cost_breakdown": call.customer_cost_breakdown or {},
                    "customer_cost_cents": call.customer_cost_cents,
                    "avg_agent_latency_ms": call.avg_agent_latency_ms,
                    "response_time_ms": call.response_time_ms,
                    "agent_interruption_count": call.ai_interruption_count,
                    "user_interruption_count": call.user_interruption_count,
                    "talk_ratio": call.talk_ratio,
                    "csat": call.overall_score,
                },
                "conversation_branch": branch,
                "branch_category": call.call_metadata.get("row_data", {}).get(
                    "branch_category", ""
                ),
                # Raw eval outputs plus per-config metadata (if available).
                "eval_outputs": {},
                # Include tool evaluation outputs (when enabled) for future
                # tooling / pipeline diagnostics in the analysis.
                "tool_outputs": call.tool_outputs or {},
                "outcome": call.call_metadata.get("row_data", {}).get("outcome", ""),
                "situation": call.call_metadata.get("row_data", {}).get(
                    "situation", ""
                ),
            }
            error_message = getattr(call, "error_message", None)
            if isinstance(error_message, str) and error_message:
                scenario_data["error_message"] = error_message
            ended_reason = getattr(call, "ended_reason", None)
            if isinstance(ended_reason, str) and ended_reason:
                scenario_data["ended_reason"] = ended_reason

            # For chat simulations, include per-call chat metrics stored on the call.
            if str(getattr(call, "simulation_call_type", "") or "").lower() in {
                "text",
                "chat",
            }:
                chat_metrics = getattr(call, "conversation_metrics_data", None)
                if isinstance(chat_metrics, dict):
                    for k, v in chat_metrics.items():
                        if v is None:
                            continue
                        scenario_data["metrics"][str(k)] = v

            raw_eval_outputs = call.eval_outputs or {}
            if (
                isinstance(raw_eval_outputs, dict)
                and allowed_eval_config_ids is not None
            ):
                filtered: dict[str, dict] = {}
                for k, v in raw_eval_outputs.items():
                    eval_config_id = str(k)
                    if eval_config_id not in allowed_eval_config_ids:
                        continue
                    if not isinstance(v, dict):
                        continue

                    eval_template_id = (eval_config_id_to_template_id or {}).get(
                        eval_config_id
                    ) or ""
                    if (
                        allowed_eval_template_ids
                        and eval_template_id not in allowed_eval_template_ids
                    ):
                        continue

                    # Attach template id to each eval output so analysis can map
                    # results to the deduplicated eval_templates list without per-scenario
                    # metadata duplication.
                    enriched = dict(v)
                    if eval_template_id:
                        enriched["eval_template_id"] = eval_template_id
                    enriched["eval_config_id"] = eval_config_id
                    filtered[eval_config_id] = enriched

                scenario_data["eval_outputs"] = filtered
            else:
                scenario_data["eval_outputs"] = (
                    raw_eval_outputs if isinstance(raw_eval_outputs, dict) else {}
                )

            scenarios.append(scenario_data)

    except Exception as e:
        logger.exception(f"Failed to construct scenarios: {str(e)}")

    return scenarios


def execute_simulation_analysis(input_data: dict) -> dict:
    """
    Execute the simulation analysis agent with prepared input data.

    This function is called by the celery task to actually run the agent.

    Args:
        input_data: Input data from AgentOptimiserRun.input_data
                   Expected format: {
                       "scenarios": list[dict],
                       "aggregate_metrics": dict,
                       "cluster_dict_by_eval": dict,
                       ...
                   }

    Returns:
        dict: Analysis result from SimulationAnalysisAgent
        Format: {
            "agent_level": {...},
            "system_level": {...},
            ...
        }

    Raises:
        str: Error message if analysis fails
    """

    try:
        scenarios = input_data.get("scenarios", [])
        aggregate_metrics = input_data.get("aggregate_metrics", {})
        cluster_dict_by_eval = input_data.get("cluster_dict_by_eval", {})
        eval_templates_list = input_data.get("eval_templates", [])
        test_execution_id = input_data.get("test_execution_id")
        simulation_type = str(
            (input_data.get("metadata") or {}).get("simulation_type") or "voice"
        ).lower()

        logger.info(
            "sim_analysis_run_start",
            test_execution_id=test_execution_id,
            simulation_type=simulation_type,
            scenario_count=len(scenarios),
            eval_template_count=len(eval_templates_list or []),
            has_eval_explanation_summary=bool(cluster_dict_by_eval),
        )

        if not scenarios:
            logger.warning(
                f"No scenarios in input for test execution {test_execution_id}"
            )
            return {
                "error": "No scenarios provided",
                "agent_level": {},
                "system_level": {},
            }

        # Run the analysis agent
        agent = SimulationAnalysisAgent()
        analysis_result = agent.analyze(
            simulation_data={
                "scenarios": scenarios,
                "eval_templates": eval_templates_list,
            },
            aggregate_metrics=aggregate_metrics,
            cluster_dict_by_eval=cluster_dict_by_eval,
            simulation_type=simulation_type,
        )

        logger.info(
            "sim_analysis_run_done",
            test_execution_id=test_execution_id,
            simulation_type=simulation_type,
        )

        return analysis_result

    except Exception as e:
        test_exec_id = input_data.get("test_execution_id") if input_data else "unknown"
        logger.exception(
            f"Simulation analysis execution failed for test execution {test_exec_id}: {str(e)}"
        )
        raise


def get_or_create_optimiser_for_test_execution(
    test_execution: TestExecution,
) -> AgentOptimiser:
    """
    Get or create an AgentOptimiser for a test execution.

    Args:
        test_execution: TestExecution instance

    Returns:
        AgentOptimiser instance
    """
    if test_execution.agent_optimiser:
        return test_execution.agent_optimiser

    optimiser = AgentOptimiser.objects.create(
        name=f"Optimiser for {test_execution.run_test.name}",
        description="Simulation analysis optimiser for test execution runs",
        configuration={"type": "simulation_analysis"},
    )

    test_execution.agent_optimiser = optimiser
    test_execution.save(update_fields=["agent_optimiser"])

    logger.info(
        f"Created optimiser {optimiser.id} for test execution {test_execution.id}"
    )

    return optimiser


# The optimiser job's time limit: the analysis (up to an hour) after the run's
# summary, which the job makes first when it is not current (the summary job's
# own limit is 1800 s). A run still pending or running past it, with room for
# a wait in the queue, was killed with its job and is not waited for.
OPTIMISER_RUN_TIME_LIMIT_SECONDS = 3600 + 1800
# How long the job may wait in the queue. One that would start later never
# starts, so the run is read as lost only once no job can still be working.
OPTIMISER_RUN_QUEUE_WAIT_SECONDS = 1200
_OPTIMISER_RUN_GIVE_UP = timedelta(
    seconds=OPTIMISER_RUN_QUEUE_WAIT_SECONDS + OPTIMISER_RUN_TIME_LIMIT_SECONDS
) + timedelta(minutes=10)
# The latest a run's job may start after the run was made: later, it could
# still be running when the run is read as lost and a person presses again, so
# it starts nothing and marks the run failed.
OPTIMISER_RUN_LATEST_START = _OPTIMISER_RUN_GIVE_UP - timedelta(
    seconds=OPTIMISER_RUN_TIME_LIMIT_SECONDS
)


def analysis_on_its_way(optimiser: AgentOptimiser | None) -> AgentOptimiserRun | None:
    """The optimiser's latest run when it is still pending or running and has
    not outlived its job, else None."""
    latest_run: AgentOptimiserRun | None = (
        optimiser.latest_run if optimiser is not None else None
    )
    if latest_run is None or latest_run.status not in (
        AgentOptimiserRun.OptimiserStatus.PENDING,
        AgentOptimiserRun.OptimiserStatus.RUNNING,
    ):
        return None
    if latest_run.created_at < timezone.now() - _OPTIMISER_RUN_GIVE_UP:
        return None
    return latest_run


def _optimiser_recordings_kept(optimiser: AgentOptimiser) -> bool:
    """Whether every run the optimiser analysed keeps call recordings.

    Asked of the run test of each run that uses the optimiser, deleted runs
    included (``run_test_recordings_kept``), in one query for the runs and one
    for the levels, each under its own statement timeout as every recording
    lookup is (``_bounded_lookup``). An optimiser no run uses, and a lookup
    that fails or runs past its timeout, read as not kept.
    """
    try:
        runs = TestExecution._base_manager.filter(agent_optimiser_id=optimiser.id)
        with _bounded_lookup():
            run_test_ids = set(runs.values_list("run_test_id", flat=True))
        if not run_test_ids:
            return False
        memo = prime_recordings_kept(
            [{"run_test_id": run_test_id} for run_test_id in run_test_ids]
        )
        return all(
            run_test_recordings_kept(run_test_id, memo) for run_test_id in run_test_ids
        )
    except Exception as error:  # noqa: BLE001 - any failure reads as not kept
        logger.warning(
            "optimiser_result_recordings_unresolved",
            error_type=type(error).__name__,
        )
        return False


def _served_optimiser_result(optimiser: AgentOptimiser, result):
    """The latest run's result as the analysis read serves it.

    The analysis may quote what it read of the calls, a recording URL
    included. A result that holds no URL is served as it is; one that does is
    served as it is only where every run the optimiser analysed keeps call
    recordings (``_optimiser_recordings_kept``), else with no URL at all
    (``without_urls``).
    """
    served = without_urls(result)
    if served == result or _optimiser_recordings_kept(optimiser):
        return result
    return served


def get_latest_optimiser_result(optimiser: AgentOptimiser | None) -> dict:
    """The latest optimiser run's result, read only.

    A run never analysed gets the message to trigger a refresh: reading
    creates no optimiser run and queues no analysis. A run left pending or
    running by a job that is gone is told failed, so a page polling it
    stops; what is stored is not changed. Either way the result is served
    as ``_served_optimiser_result`` serves it.
    """
    latest_run = optimiser.latest_run if optimiser is not None else None

    if optimiser is None or not latest_run:
        return {
            "response": None,
            "status": "completed",
            "message": "No optimiser runs found. Trigger a refresh to start analysis.",
        }

    if (
        latest_run.status
        in (
            AgentOptimiserRun.OptimiserStatus.PENDING,
            AgentOptimiserRun.OptimiserStatus.RUNNING,
        )
        and analysis_on_its_way(optimiser) is None
    ):
        return {
            "response": _served_optimiser_result(optimiser, latest_run.result),
            "status": AgentOptimiserRun.OptimiserStatus.FAILED,
            "message": (
                "The last analysis stopped before it finished. "
                "Trigger a refresh to start a new one."
            ),
            "last_updated": latest_run.updated_at.isoformat(),
        }

    return {
        "response": _served_optimiser_result(optimiser, latest_run.result),
        "status": latest_run.status,
        "last_updated": latest_run.updated_at.isoformat(),
    }


def create_optimiser_run_for_test_execution(
    test_execution: TestExecution,
    optimiser: AgentOptimiser,
    *,
    prepare_input: bool = True,
) -> AgentOptimiserRun | None:
    """
    Create a new optimiser run for a test execution. The caller hands its job
    over, with ``dispatch_optimiser_run``, once the run is committed.

    Pass ``prepare_input=False`` when holding a ``TestExecution`` row lock so
    the pending run is committed promptly and ``populate_optimiser_run_input``
    can prepare the analysis payload after the lock is released.

    Args:
        test_execution: TestExecution instance
        optimiser: AgentOptimiser instance
        prepare_input: Whether to build ``input_data`` inline before creating

    Returns:
        AgentOptimiserRun instance or None if input data couldn't be prepared

    Raises:
        SimulationInvestigationConflict: Debug failures' rule refuses the run.
    """
    # Imported here: the rule's run-results queries import simulate.tasks, which
    # imports this module.
    from tfc.routers import force_primary
    from tracer.services.simulation_investigation import debug_failures_refusal

    with force_primary():
        refusal = debug_failures_refusal(test_execution)
    if refusal is not None:
        raise refusal

    if prepare_input:
        input_data = prepare_simulation_analysis_input(str(test_execution.id))

        if not input_data:
            logger.warning(
                f"Unable to prepare input data for test execution {test_execution.id}"
            )
            return None
    else:
        input_data = {
            "test_execution_id": str(test_execution.id),
            "cluster_dict_by_eval": None,
        }

    run = AgentOptimiserRun.objects.create(
        agent_optimiser=optimiser,
        input_data=input_data,
    )

    logger.info(
        f"Created optimiser run {run.id} for test execution {test_execution.id}"
    )

    return run


def populate_optimiser_run_input(
    run: AgentOptimiserRun,
    test_execution_id,
) -> bool:
    """Prepare and persist ``input_data`` for a newly claimed pending run.

    Runs outside the ``TestExecution`` row lock so large runs do not hold the
    execution locked during call aggregation/serialization. Deletes the
    un-dispatched pending placeholder if no valid input can be prepared or if
    preparation raises a server error.
    """
    token = _RAISE_ON_PREPARE_ERROR.set(True)
    try:
        input_data = prepare_simulation_analysis_input(str(test_execution_id))
    except Exception:
        AgentOptimiserRun.objects.filter(
            id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
        ).delete()
        raise
    finally:
        _RAISE_ON_PREPARE_ERROR.reset(token)

    if not input_data:
        logger.warning(
            "optimiser_input_prepare_empty",
            test_execution_id=str(test_execution_id),
        )
        AgentOptimiserRun.objects.filter(
            id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
        ).delete()
        return False

    try:
        AgentOptimiserRun.objects.filter(
            id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
        ).update(
            input_data=input_data,
            updated_at=timezone.now(),
        )
        run.input_data = input_data
    except Exception:
        AgentOptimiserRun.objects.filter(
            id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
        ).delete()
        raise
    return True


def dispatch_optimiser_run(run: AgentOptimiserRun, test_execution_id) -> None:
    """Hand the run's job over; a hand-off that fails marks the run failed,
    only while it is still pending: a worker that took the job before the
    answer was lost has it running, and that is left as it is."""
    from simulate.tasks.agent_optimiser_tasks import execute_optimiser_run

    try:
        execute_optimiser_run.delay(str(run.id))
    except Exception as dispatch_error:
        metadata = {
            **(run.metadata or {}),
            "error": {"dispatch_error": str(dispatch_error)},
        }
        if AgentOptimiserRun.objects.filter(
            id=run.id, status=AgentOptimiserRun.OptimiserStatus.PENDING
        ).update(
            status=AgentOptimiserRun.OptimiserStatus.FAILED,
            metadata=metadata,
            updated_at=timezone.now(),
        ):
            run.status = AgentOptimiserRun.OptimiserStatus.FAILED
            run.metadata = metadata
        logger.exception(
            "optimiser_run_dispatch_failed",
            optimiser_run_id=str(run.id),
            test_execution_id=str(test_execution_id),
            error=str(dispatch_error),
        )


def get_agent_definition_prompt(
    agent_definition_id: str,
    agent_version_id: str | None = None,
) -> dict | None:
    """
    Get the agent definition's prompt/description.

    Prioritizes getting data from the agent version's configuration snapshot
    if a version ID is provided. Falls back to agent definition data.

    Args:
        agent_definition_id: UUID of the agent definition
        agent_version_id: Optional UUID of the specific agent version used

    Returns:
        dict containing agent prompt details or None if not found
        Format: {
            "agent_id": str,
            "agent_name": str,
            "description": str,
            "provider": str,
            "agent_type": str,
            "version_id": str | None,
            "version_number": int | None
        }
    """
    try:
        agent_def = AgentDefinition.objects.get(id=agent_definition_id)

        if agent_version_id:
            from simulate.models import AgentVersion

            try:
                version = AgentVersion.objects.get(id=agent_version_id)
                snapshot = version.configuration_snapshot or {}

                return {
                    "agent_id": str(agent_def.id),
                    "inbound": snapshot.get("inbound", agent_def.inbound),
                    "agent_name": snapshot.get("agent_name", agent_def.agent_name),
                    "description": snapshot.get("description", agent_def.description),
                    "provider": snapshot.get("provider", agent_def.provider),
                    "agent_type": snapshot.get("agent_type", agent_def.agent_type),
                    "version_id": str(version.id),
                    "version_number": version.version_number,
                }
            except AgentVersion.DoesNotExist:
                logger.warning(
                    f"Agent version {agent_version_id} not found, falling back to agent definition"
                )

        result = {
            "agent_id": str(agent_def.id),
            "inbound": agent_def.inbound,
            "agent_name": agent_def.agent_name,
            "description": agent_def.description,
            "provider": agent_def.provider,
            "agent_type": agent_def.agent_type,
            "version_id": None,
            "version_number": None,
        }

        return result

    except AgentDefinition.DoesNotExist:
        logger.warning(f"Agent definition not found: {agent_definition_id}")
        return None
    except Exception as e:
        logger.exception(f"Error fetching agent definition prompt: {e}")
        return None


def get_call_executions_with_details(test_execution_id: str) -> list[dict] | None:
    """
    Get all call executions with transcripts, scenario data, and evaluations.

    Args:
        test_execution_id: UUID of the test execution

    Returns:
        list of call execution dicts or None if error
        Format: [{
            "call_execution_id": str,
            "status": str,
            "phone_number": str,
            "duration_seconds": int | None,
            "transcripts": list[dict],
            "scenario_data": dict,
            "evaluations": list[dict],
            "metrics": dict,
        }]
    """
    try:
        test_execution = TestExecution.objects.get(id=test_execution_id)

        status_filter = ["completed"]

        call_executions = list(
            CallExecution.objects.filter(
                test_execution=test_execution,
                status__in=status_filter,
            ).select_related("scenario")
        )

        # Fetch eval configs and ordered transcripts once per batch to avoid N+1.
        run_test = test_execution.run_test
        eval_configs = list(
            SimulateEvalConfig.objects.filter(run_test=run_test).select_related(
                "eval_template"
            )
        )
        transcripts_by_call = _prefetch_transcripts_by_call(call_executions)

        results = []
        for call in call_executions:
            call_data = _build_call_execution_data(
                call,
                test_execution,
                eval_configs,
                prefetched_transcripts=transcripts_by_call.get(call.id, []),
            )
            results.append(call_data)

        return results

    except TestExecution.DoesNotExist:
        logger.warning(f"Test execution not found: {test_execution_id}")
        return None
    except Exception as e:
        logger.exception(f"Error fetching call executions: {e}")
        return None


def _prefetch_transcripts_by_call(
    call_executions: list[CallExecution],
) -> dict:
    """Fetch ordered transcripts for a batch of calls in one query."""
    call_ids = [call.id for call in call_executions]
    if not call_ids:
        return {}
    by_call: dict = {call_id: [] for call_id in call_ids}
    for transcript in CallTranscript.objects.filter(
        call_execution_id__in=call_ids
    ).order_by("call_execution_id", "start_time_ms"):
        by_call.setdefault(transcript.call_execution_id, []).append(transcript)
    return by_call


def _make_lazy_transcript_loader(
    call: CallExecution,
    prefetched_transcripts: list | None = None,
):
    """Return a memoized zero-arg loader for a call's formatted transcript."""
    cached: list[str] = []

    def _load() -> str:
        if not cached:
            if prefetched_transcripts is not None:
                cached.append(_format_transcript_text(prefetched_transcripts))
            else:
                cached.append(_get_transcript_text(call))
        return cached[0]

    return _load


def _build_call_execution_data(
    call: CallExecution,
    test_execution: TestExecution,
    eval_configs: list,
    *,
    prefetched_transcripts: list | None = None,
) -> dict:
    """Build a complete call execution data dict."""
    transcripts = _get_transcripts_for_call(
        call, prefetched_transcripts=prefetched_transcripts
    )
    scenario_data = _get_scenario_data(call)
    transcript_text_loader = _make_lazy_transcript_loader(
        call, prefetched_transcripts=prefetched_transcripts
    )
    evaluations = _get_evaluations_for_call(
        call, eval_configs, transcript_text_loader=transcript_text_loader
    )

    return {
        "call_execution_id": str(call.id),
        "status": call.status,
        "phone_number": call.phone_number,
        "duration_seconds": call.duration_seconds,
        "started_at": call.started_at.isoformat() if call.started_at else None,
        "completed_at": call.completed_at.isoformat() if call.completed_at else None,
        "recording_url": call.recording_url,
        "transcripts": transcripts,
        "scenario_data": scenario_data,
        "evaluations": evaluations,
        "metrics": {
            "overall_score": call.overall_score,
            "response_time_ms": call.response_time_ms,
            "avg_agent_latency_ms": call.avg_agent_latency_ms,
            "user_interruption_count": call.user_interruption_count,
            "ai_interruption_count": call.ai_interruption_count,
            "talk_ratio": call.talk_ratio,
            "user_wpm": call.user_wpm,
            "bot_wpm": call.bot_wpm,
        },
        "eval_outputs": call.eval_outputs,
    }


def _get_transcripts_for_call(
    call: CallExecution, *, prefetched_transcripts: list | None = None
) -> list[dict]:
    """Get transcripts for a call execution."""
    transcripts = (
        prefetched_transcripts
        if prefetched_transcripts is not None
        else CallTranscript.objects.filter(call_execution=call).order_by(
            "start_time_ms"
        )
    )

    return [
        {
            "speaker_role": t.speaker_role,
            "content": t.content,
            "start_time_ms": t.start_time_ms,
            "end_time_ms": t.end_time_ms,
            "confidence_score": t.confidence_score,
        }
        for t in transcripts
    ]


def _get_scenario_data(call: CallExecution) -> dict:
    """
    Get scenario data (columns/row data) for a call execution.
    Fetches from the dataset if available.
    """
    scenario = call.scenario
    if not scenario:
        return {"columns": {}, "metadata": call.call_metadata.get("row_data", {})}

    scenario_data = {
        "scenario_id": str(scenario.id),
        "scenario_name": scenario.name,
        "scenario_type": scenario.scenario_type,
        "source": scenario.source,
        "columns": {},
        "row_data": call.call_metadata.get("row_data", {}),
    }

    if scenario.dataset and call.row_id:
        column_data = _fetch_dataset_row_columns(scenario.dataset.id, call.row_id)
        scenario_data["columns"] = column_data

    return scenario_data


def _fetch_dataset_row_columns(dataset_id: str, row_id: str) -> dict:
    """Fetch column data for a specific dataset row."""
    try:
        row = Row.objects.filter(id=row_id, dataset_id=dataset_id).first()
        if not row:
            return {}

        cells = Cell.objects.filter(row=row).select_related("column")

        column_data = {}
        for cell in cells:
            column_data[str(cell.column.id)] = {
                "value": cell.value,
                "data_type": cell.column.data_type,
                "column_name": str(cell.column.name),
            }

        return column_data

    except Exception as e:
        logger.exception(f"Error fetching dataset row columns: {e}")
        return {}


def _get_evaluations_for_call(
    call: CallExecution,
    eval_configs: list,
    *,
    transcript_text_loader=None,
) -> list[dict]:
    if transcript_text_loader is None:
        transcript_text_loader = _make_lazy_transcript_loader(call)
    evaluations = []
    for config in eval_configs:
        eval_data = _build_evaluation_data(
            config, call, transcript_text_loader=transcript_text_loader
        )
        evaluations.append(eval_data)

    return evaluations


def _build_evaluation_data(
    config: SimulateEvalConfig,
    call: CallExecution,
    *,
    transcript_text_loader=None,
) -> dict:
    """
    Build evaluation data with inputs separated into audio and text,
    including actual data values used for evaluation.
    """
    template = config.eval_template
    required_keys = template.config.get("required_keys", [])
    mapping = config.mapping or {}
    row_data = call.call_metadata.get("row_data", {})
    if transcript_text_loader is None:
        transcript_text_loader = _make_lazy_transcript_loader(call)

    # Build data dict with required_key: value
    data = {}

    for key in required_keys:
        mapped_field = mapping.get(key, key)
        actual_value = _get_actual_value_for_key(
            key,
            mapped_field,
            call,
            row_data,
            transcript_text_loader=transcript_text_loader,
        )
        data[key] = actual_value

    eval_result = None
    if call.eval_outputs:
        eval_result = call.eval_outputs.get(str(config.id))

    return {
        "eval_config_id": str(config.id),
        "eval_template_id": str(template.id),
        "eval_name": config.name or template.name,
        "eval_template_name": template.name,
        "description": template.description,
        "criteria": template.criteria,
        "output_type": template.config.get("output", ""),
        "required_keys": required_keys,
        "data": data,
        "mapping": mapping,
        "config": run_settings(config.config),
        "eval_tags": template.eval_tags,
        "model": config.model or template.model,
        "binding_model": config.model,
        "result": eval_result,
        "eval_type_id": template.config.get("eval_type_id"),
        "template_config": template.config,
    }


def _get_actual_value_for_key(
    key: str,
    mapped_field: str,
    call: CallExecution,
    row_data: dict,
    *,
    transcript_text_loader=None,
) -> any:
    """
    Get the actual value for an evaluation input key.
    Checks multiple sources: special fields, row_data, call attributes.
    """

    def _resolve_transcript() -> str:
        if transcript_text_loader is not None:
            return str(transcript_text_loader())
        return _get_transcript_text(call)

    # Resolve special/built-in fields lazily so non-transcript keys never query transcripts.
    special_fields = {
        "transcript": _resolve_transcript,
        "recording_url": lambda: call.recording_url,
        "stereo_recording_url": lambda: call.stereo_recording_url,
        "stereo_audio": lambda: call.stereo_recording_url,
        "recording": lambda: call.recording_url,
        "audio": lambda: call.recording_url,
        "call_summary": lambda: call.call_summary,
        "duration": lambda: call.duration_seconds,
        "duration_seconds": lambda: call.duration_seconds,
    }

    # Check if key matches a special field
    key_lower = key.lower()
    for special_key, getter in special_fields.items():
        if special_key in key_lower:
            return getter()

    # Check if mapped_field matches a special field
    mapped_lower = mapped_field.lower()
    for special_key, getter in special_fields.items():
        if special_key == mapped_lower:
            return getter()

    # Check row_data for the mapped field
    if mapped_field in row_data:
        return row_data[mapped_field]

    # Check row_data for the key itself
    if key in row_data:
        return row_data[key]

    # Check call_metadata
    if mapped_field in call.call_metadata:
        return call.call_metadata[mapped_field]

    return None


def _format_transcript_text(transcripts) -> str:
    """Format an iterable of transcript rows into role-prefixed lines."""
    transcript_lines = []
    for t in transcripts:
        role = t.speaker_role.upper() if t.speaker_role else "UNKNOWN"
        transcript_lines.append(f"{role}: {t.content}")
    return "\n".join(transcript_lines)


def _get_transcript_text(call: CallExecution) -> str:
    """Get formatted transcript text from a call execution in a single query."""
    transcripts = list(
        CallTranscript.objects.filter(call_execution=call).order_by("start_time_ms")
    )
    if not transcripts:
        return ""
    return _format_transcript_text(transcripts)


def _get_prompt_from_run_test(run_test) -> dict | None:
    from model_hub.models.run_prompt import PromptVersion

    if run_test.source_type != "prompt" or not run_test.prompt_version_id:
        return None
    try:
        version = PromptVersion.objects.get(id=run_test.prompt_version_id)
        snapshot = version.prompt_config_snapshot or {}
        messages = snapshot.get("messages", [])
        texts = []
        for msg in messages:
            content = msg.get("content", "")
            if isinstance(content, list):
                for part in content:
                    if isinstance(part, dict) and part.get("text"):
                        texts.append(part["text"])
            elif isinstance(content, str) and content:
                texts.append(content)
        description = "\n".join(texts)
        return {
            "description": description,
            "inbound": True,
        }
    except PromptVersion.DoesNotExist:
        logger.warning(f"Prompt version {run_test.prompt_version_id} not found")
        return None


def get_full_test_execution_data(test_execution_id: str) -> dict | None:
    """
    Get complete test execution data including agent prompts,
    simulator prompt, and all call executions.

    Args:
        test_execution_id: UUID of the test execution

    Returns:
        Complete test execution data dict or None if error
        Format: {
            "test_execution_id": str,
            "status": str,
            "run_test_name": str,
            "agent_definition_prompt": dict,
            "simulator_agent_prompt": dict | None,
            "call_executions": list[dict],
            "metadata": dict,
        }
    """
    try:
        test_execution = TestExecution.objects.select_related(
            "run_test__prompt_version",
            "simulator_agent",
            "agent_definition",
            "agent_version",
        ).get(id=test_execution_id)

        agent_prompt = get_agent_definition_prompt(
            test_execution.agent_definition_id, test_execution.agent_version_id
        )
        if agent_prompt is None:
            agent_prompt = _get_prompt_from_run_test(test_execution.run_test)
        call_executions = get_call_executions_with_details(test_execution_id)

        return {
            "test_execution_id": str(test_execution.id),
            "status": test_execution.status,
            "run_test_name": test_execution.run_test.name,
            "agent_definition_prompt": agent_prompt or {},
            "call_executions": call_executions or [],
            "metadata": {
                "total_scenarios": test_execution.total_scenarios,
                "total_calls": test_execution.total_calls,
                "completed_calls": test_execution.completed_calls,
                "failed_calls": test_execution.failed_calls,
                "started_at": (
                    test_execution.started_at.isoformat()
                    if test_execution.started_at
                    else None
                ),
                "completed_at": (
                    test_execution.completed_at.isoformat()
                    if test_execution.completed_at
                    else None
                ),
            },
        }

    except TestExecution.DoesNotExist:
        logger.warning(f"Test execution not found: {test_execution_id}")
        return None
    except Exception as e:
        logger.exception(f"Error fetching full test execution data: {e}")
        return None

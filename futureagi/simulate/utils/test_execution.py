import structlog
from django.db.models import Avg, Count, Q

from simulate.models import (
    CallExecution,
    Scenarios,
    SimulateEvalConfig,
    TestExecution,
)
from simulate.serializers.test_execution import CallExecutionDetailSerializer
from simulate.services.eval_analytics import aggregate_eval_scores
from simulate.services.run_results_v3_scoring import live_eval_specs

logger = structlog.get_logger(__name__)


def _eval_average_fields(
    eval_scores: dict[tuple[str, str], list[float]], reserved: set[str]
) -> dict[str, float]:
    """Average each evaluation binding's scores under its own ``avg_<name>`` key.

    ``eval_scores`` is keyed by (binding id, display name). Keys in ``reserved``
    stay with the built-in metrics. When a binding's key is already taken, it
    gets the next free ``_2``, ``_3`` suffix, skipping any key another binding's
    name produces on its own. Ties go to the lower binding id.
    """
    entries = sorted(
        (f"avg_{name.lower().replace(' ', '_')}", binding_id, name, scores)
        for (binding_id, name), scores in eval_scores.items()
        if scores
    )
    natural_fields = {field for field, *_ in entries}
    averages: dict[str, float] = {}
    for field, _binding_id, _name, scores in entries:
        key, suffix = field, 1
        while (
            key in reserved
            or key in averages
            or (key != field and key in natural_fields)
        ):
            suffix += 1
            key = f"{field}_{suffix}"
        averages[key] = round(sum(scores) / len(scores), 1)
    return averages


def calculate_aggregate_metrics(call_executions, *, live_evals):
    """
    Calculates aggregate metrics from a queryset of call executions.

    ``live_evals`` are the run test's live eval configs with their scoring
    specs: each evaluation average grades its cells by its binding's settings,
    as run results do.
    """
    try:
        stats = call_executions.aggregate(
            total_calls=Count("id"),
            completed_calls=Count(
                "id", filter=Q(status=CallExecution.CallStatus.COMPLETED)
            ),
            pending_calls=Count(
                "id", filter=Q(status=CallExecution.CallStatus.PENDING)
            ),
            queued_calls=Count(
                "id", filter=Q(status=CallExecution.CallStatus.REGISTERED)
            ),
            failed_calls=Count("id", filter=Q(status=CallExecution.CallStatus.FAILED)),
            connected_calls=Count("id", filter=Q(duration_seconds__gt=0)),
            avg_score=Avg("overall_score"),
            avg_response=Avg("response_time_ms"),
            avg_agent_latency=Avg("avg_agent_latency_ms"),
            avg_user_interruption_count=Avg("user_interruption_count"),
            avg_talk_ratio=Avg("talk_ratio"),
        )
        total_calls = stats["total_calls"] or 0
        if total_calls == 0:
            return {}

        completed_calls = stats["completed_calls"] or 0
        success_rate = round((completed_calls / total_calls * 100), 1)

        pending_calls = stats["pending_calls"] or 0
        queued_calls = stats["queued_calls"] or 0
        failed_calls = stats["failed_calls"] or 0
        calls_attempted = total_calls - pending_calls - queued_calls
        connected_calls = stats["connected_calls"] or 0
        calls_connected_percentage = (
            round((connected_calls / calls_attempted * 100), 2)
            if calls_attempted > 0
            else 0.0
        )

        # Each graded binding's mean, as run results grade its cells.
        eval_scores = aggregate_eval_scores(call_executions, live_evals)

        avg_score = (
            round(float(stats["avg_score"]), 1) if stats["avg_score"] is not None else 0
        )
        avg_response = (
            round(float(stats["avg_response"]))
            if stats["avg_response"] is not None
            else 0
        )
        avg_agent_latency = (
            round(float(stats["avg_agent_latency"]))
            if stats["avg_agent_latency"] is not None
            else 0
        )
        avg_user_interruption_count = (
            round(float(stats["avg_user_interruption_count"]), 1)
            if stats["avg_user_interruption_count"] is not None
            else 0
        )
        avg_talk_ratio = (
            round(float(stats["avg_talk_ratio"]), 2)
            if stats["avg_talk_ratio"] is not None
            else 0
        )
        agent_talk_percentage = (
            round((avg_talk_ratio / (avg_talk_ratio + 1)) * 100, 1)
            if avg_talk_ratio > 0
            else 0
        )
        customer_talk_percentage = (
            round((1 / (avg_talk_ratio + 1)) * 100, 1) if avg_talk_ratio > 0 else 0
        )

        aggregate_metrics_data = {
            "total_calls": total_calls,
            "success_rate": success_rate,
            "avg_score": avg_score,
            "avg_response": avg_response,
            "calls_attempted": calls_attempted,
            "connected_calls": connected_calls,
            "calls_connected_percentage": calls_connected_percentage,
            "avg_agent_latency": avg_agent_latency,
            "avg_user_interruption_count": avg_user_interruption_count,
            "agent_talk_percentage": agent_talk_percentage,
            "customer_talk_percentage": customer_talk_percentage,
            "failed_calls": failed_calls,
        }
        aggregate_metrics_data.update(
            _eval_average_fields(eval_scores, reserved=set(aggregate_metrics_data))
        )
        return aggregate_metrics_data
    except Exception as e:
        logger.error("aggregate_metrics_failed", error_type=type(e).__name__)
        return {}


def get_test_execution_results(test_execution_id):
    """
    Get a specific test execution with all its details and call executions.
    This function returns all results without pagination, filtering, or sorting.
    """
    try:
        # Get the test execution
        test_execution = TestExecution.objects.get(
            id=test_execution_id,
            run_test__deleted=False,
        )

        # Get call executions for this test execution
        call_executions = (
            CallExecution.objects.filter(test_execution=test_execution)
            .select_related(
                "scenario",
                "test_execution",
                "test_execution__simulator_agent",
                "test_execution__agent_definition",
            )
            .prefetch_related("transcripts", "snapshots")
        )

        # Calculate aggregate metrics
        aggregate_metrics = calculate_aggregate_metrics(
            call_executions, live_evals=live_eval_specs(test_execution.run_test_id)
        )

        # Get eval configs
        eval_configs = SimulateEvalConfig.objects.filter(
            run_test=test_execution.run_test, deleted=False
        )
        eval_configs_map = {str(config.id): config for config in eval_configs}

        # Get scenarios for dynamic columns
        scenarios = Scenarios.objects.filter(
            id__in=test_execution.scenario_ids, deleted=False
        )
        scenarios_map = {str(scenario.id): scenario for scenario in scenarios}

        # Serialize the call executions
        call_executions_serializer = CallExecutionDetailSerializer(
            call_executions,
            many=True,
            context={"eval_configs": eval_configs_map, "scenarios": scenarios_map},
        )

        # Construct response data
        response_data = {
            "results": call_executions_serializer.data,
            "aggregate_metrics": aggregate_metrics,
        }

        return response_data

    except Exception as e:
        logger.error("test_execution_results_failed", error_type=type(e).__name__)
        return {"error": "Failed to retrieve test execution results."}


DEFAULT_VOICE_SIM_COL = [
    {"column_name": "Timestamp", "id": "timestamp", "visible": True},
    {
        "column_name": "Call Details",
        "id": "call_details",
        "visible": True,
    },
    {
        "column_name": "CSAT",
        "id": "overall_score",
        "visible": True,
    },
    {
        "column_name": "Agent interruption",
        "id": "ai_interruption_count",
        "visible": False,
    },
    {
        "column_name": "Simulator interruption",
        "id": "user_interruption_count",
        "visible": False,
    },
    {
        "column_name": "Turn Count",
        "id": "turn_count",
        "visible": True,
    },
    {
        "column_name": "Agent Talk (%)",
        "id": "agent_talk_percentage",
        "visible": True,
    },
    {"column_name": "Latency", "id": "latency", "visible": False},
    {
        "column_name": "Provider Call ID",
        "id": "service_provider_call_id",
        "visible": False,
    },
]


DEFAULT_CHAT_SIM_COL = [
    {
        "column_name": "Chat Details",
        "id": "call_details",
        "visible": True,
    },
    {
        "column_name": "CSAT",
        "id": "overall_score",
        "visible": True,
    },
    {
        "column_name": "Total Tokens",
        "id": "total_tokens",  # This is the total tokens from the conversation
        "visible": False,
    },
    {
        # Note: input_tokens = simulator tokens (role="user" under our chat dashboard convention)
        "column_name": "Input Tokens",
        "id": "input_tokens",
        "visible": False,
    },
    {
        # Note: output_tokens = agent tokens (role="assistant" under our chat dashboard convention)
        "column_name": "Output Tokens",
        "id": "output_tokens",
        "visible": False,
    },
    {
        "column_name": "Average Latency (ms)",
        "id": "avg_latency_ms",
        "visible": False,
    },
    {
        "column_name": "Turn Count",
        "id": "turn_count",
        "visible": False,
    },
]


# Legacy camelCase → snake_case id map for column_order entries persisted before
# the DRF camel-case middleware was removed. The frontend grid matches cell
# renderers and value selectors by snake_case ids, so any stored execution
# metadata carrying old camelCase ids renders empty cells until normalized.
LEGACY_SIM_COLUMN_ID_MAP = {
    "callDetails": "call_details",
    "overallScore": "overall_score",
    "aiInterruptionCount": "ai_interruption_count",
    "userInterruptionCount": "user_interruption_count",
    "turnCount": "turn_count",
    "agentTalkPercentage": "agent_talk_percentage",
    "serviceProviderCallId": "service_provider_call_id",
    "totalTokens": "total_tokens",
    "inputTokens": "input_tokens",
    "outputTokens": "output_tokens",
    "avgLatencyMs": "avg_latency_ms",
}

"""
Simulation Dashboard Query Builder for ClickHouse.

Translates a widget ``query_config`` (with ``source: "simulation"``) into
ClickHouse SQL queries.  Mirrors :class:`DatasetQueryBuilder` but queries
the ``simulate_calls`` view (via simulate_call_execution + dictionaries).

Supports two metric types:
- **system_metric** -- call_count, duration, cost, score, latency,
  interruptions, WPM, talk_ratio, etc.
- **eval_metric** -- aggregates from eval_outputs JSONB stored on each call

Breakdowns:
- scenario, agent_definition, agent_version, call_type (voice/text), status
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING, Any
from uuid import UUID

from tracer.services.clickhouse.query_builders.dashboard import (
    _PRESENCE_FILTER_OP_ALIAS,
    InvalidMetricCombinationError,
)
from tracer.services.clickhouse.query_builders.dashboard_base import (
    FILTER_OPERATORS,
    GRANULARITY_TO_CH,
    PRESET_RANGES,
    DashboardQueryBuilderBase,
    _coerce_filter_value,
    _generate_time_buckets,
    _parse_dt,
    rescale_rate_to_percent,
)
from tracer.services.clickhouse.query_builders.filters import (
    build_null_test_predicate,
)

if TYPE_CHECKING:
    from simulate.models.eval_config import SimulateEvalConfig
    from simulate.services.run_results_v3_scoring import EvalScoringSpec

_SAFE_KEY_RE = re.compile(r"^[a-zA-Z0-9._\-]+$")

# Metrics whose column expression emits a 0/1 indicator per row.
_RATE_INDICATOR_METRICS = frozenset({"success_rate", "failure_rate"})
_STRING_DIMENSION_METRICS = frozenset(
    {
        "simulation",
        "scenario",
        "agent_definition",
        "agent_version",
        "persona",
        "call_type",
        "status",
        "ended_reason",
        "scenario_type",
        "run_test",
        "test_execution",
        "persona_gender",
        "persona_age_group",
        "persona_location",
        "persona_profession",
        "persona_personality",
        "persona_communication_style",
        "persona_accent",
        "persona_language",
        "persona_conversation_speed",
    }
)


def _sql_string_list(values: Iterable[str]) -> str:
    """Format constant string tokens as SQL string literals."""
    return ", ".join(
        "'" + str(value).replace("\\", "\\\\").replace("'", "\\'") + "'"
        for value in values
    )


def _json_text(src: str, *path: str) -> str:
    """ClickHouse twin of PostgreSQL ``->>`` over a pre-extracted JSON string.

    ``JSONType`` returns the Enum8 value ``'Null'`` for missing paths and invalid
    JSON (never ``''``), so comparing against ``'String'`` and ``'Null'`` covers
    every branch safely.
    """
    if not path:
        return (
            f"multiIf(JSONType({src}) = 'String', JSONExtractString({src}), "
            f"JSONType({src}) = 'Null', CAST(NULL, 'Nullable(String)'), {src})"
        )
    path_args = ", ".join(f"'{key}'" for key in path)
    return (
        f"multiIf(JSONType({src}, {path_args}) = 'String', "
        f"JSONExtractString({src}, {path_args}), "
        f"JSONType({src}, {path_args}) = 'Null', "
        "CAST(NULL, 'Nullable(String)'), "
        f"JSONExtractRaw({src}, {path_args}))"
    )


def _norm_text(expr: str) -> str:
    return f"lower(trimBoth({expr}))"


def _eval_measured_sql() -> str:
    from simulate.services.run_results_v3_scoring import UNMEASURED_EVAL_STATUSES

    status_expr = _norm_text(f"ifNull({_json_text('entry', 'status')}, '')")
    return f"{status_expr} NOT IN ({_sql_string_list(UNMEASURED_EVAL_STATUSES)})"


def _normalized_eval_number_sql(norm_expr: str, *, pass_fail: bool) -> str:
    from simulate.services.run_results_v3_expressions import (
        MAX_SCORE_TEXT_LENGTH,
        RANGE_CHECKED_TEXT_PATTERN,
        SCORE_MAGNITUDE_RANGE,
    )

    text_expr = f"ifNull({norm_expr}, '')"
    pattern_sql = RANGE_CHECKED_TEXT_PATTERN.replace("\\", "\\\\").replace("'", "\\'")
    low, high = SCORE_MAGNITUDE_RANGE
    num_expr = f"toFloat64OrNull({text_expr})"
    in_range = (
        f"(length({text_expr}) <= {MAX_SCORE_TEXT_LENGTH} "
        f"AND match({text_expr}, '{pattern_sql}') "
        f"AND (NOT match(splitByChar('e', {text_expr})[1], '[1-9]') "
        f"OR (isFinite({num_expr}) "
        f"AND abs({num_expr}) >= {float(low)!r} "
        f"AND abs({num_expr}) <= {float(high)!r})))"
    )
    if pass_fail:
        converted = f"if({num_expr} > 0.0, 1.0, 0.0)"
    else:
        converted = (
            f"least(greatest(if({num_expr} > 1.0, {num_expr} / 100.0, {num_expr}), "
            "0.0), 1.0)"
        )
    return f"multiIf({in_range}, {converted}, CAST(NULL, 'Nullable(Float64)'))"


def _raw_eval_score_sql(spec: EvalScoringSpec | None) -> str:
    from simulate.services.run_results_v3_scoring import score_tokens

    raw_text = (
        "coalesce("
        f"{_json_text('out', 'score')}, "
        f"{_json_text('out', 'result')}, "
        f"{_json_text('out', 'output')}, "
        f"{_json_text('out', 'choice')}, "
        f"{_json_text('out', 'value')}, "
        f"{_json_text('out')}"
        ")"
    )
    norm_raw = _norm_text(raw_text)
    positive, negative = score_tokens(spec)
    numeric_score = _normalized_eval_number_sql(
        norm_raw,
        pass_fail=spec is not None and spec.output_type == "pass_fail",
    )
    base_score = (
        "multiIf("
        f"ifNull({norm_raw} IN ({_sql_string_list(positive)}), 0), "
        "CAST(1.0, 'Nullable(Float64)'), "
        f"ifNull({norm_raw} IN ({_sql_string_list(negative)}), 0), "
        "CAST(0.0, 'Nullable(Float64)'), "
        f"{numeric_score})"
    )
    if spec is None:
        return (
            "multiIf("
            "JSONType(out) = 'Object', "
            "multiIf("
            "JSONType(out, 'score') IN ('Int64', 'UInt64', 'Double'), "
            f"{numeric_score}, "
            "CAST(NULL, 'Nullable(Float64)')), "
            f"{base_score})"
        )
    return base_score


# Twin: cell_expressions in simulate/services/run_results_v3_queries.py; change both.
# TODO: deterministic binding choice_scores weighting is not yet ported here.
def _eval_cell_sql(spec: EvalScoringSpec | None) -> tuple[str, str, str]:
    """Return ``(score_sql, passed_sql, failed_sql)`` over inner ``entry`` / ``out``."""
    from simulate.services.run_results_v3_scoring import NATIVE_FAILED, NATIVE_PASSED

    out_norm = _norm_text(_json_text("out"))
    if spec is None:
        score_sql = _raw_eval_score_sql(None)
        passed_sql = f"ifNull({out_norm} IN ({_sql_string_list(NATIVE_PASSED)}), 0)"
        failed_sql = f"ifNull({out_norm} IN ({_sql_string_list(NATIVE_FAILED)}), 0)"
        return score_sql, passed_sql, failed_sql

    final_pass = (
        f"(ifNull({out_norm} = 'passed', 0) "
        "OR JSONExtractRaw(out, 'failure') = 'false')"
    )
    final_fail = (
        f"(ifNull({out_norm} = 'failed', 0) OR JSONExtractRaw(out, 'failure') = 'true')"
    )
    if spec.output_type != "pass_fail":
        stored_verdict = (
            f"ifNull({_norm_text(_json_text('entry', 'output_type'))} "
            "IN ('pass/fail', 'pass_fail'), 0)"
        )
        final_pass = f"({final_pass} AND {stored_verdict})"
        final_fail = f"({final_fail} AND {stored_verdict})"

    if spec.threshold is None:
        score_sql = (
            f"multiIf({final_pass}, CAST(1.0, 'Nullable(Float64)'), "
            f"{final_fail}, CAST(0.0, 'Nullable(Float64)'), "
            "CAST(NULL, 'Nullable(Float64)'))"
        )
        return score_sql, final_pass, final_fail

    raw_score = _raw_eval_score_sql(spec)
    default_score = f"(1.0 - ({raw_score}))" if spec.reverse_output else raw_score
    score_sql = (
        f"multiIf({final_pass}, CAST(1.0, 'Nullable(Float64)'), "
        f"{final_fail}, CAST(0.0, 'Nullable(Float64)'), "
        f"{default_score})"
    )
    if spec.output_type == "pass_fail":
        raw_pass = f"ifNull(({raw_score}) > 0.0, 0)"
        raw_fail = f"ifNull(({raw_score}) <= 0.0, 0)"
    else:
        threshold_lit = repr(float(spec.threshold))
        raw_pass = f"ifNull(({raw_score}) >= {threshold_lit}, 0)"
        raw_fail = f"ifNull(({raw_score}) < {threshold_lit}, 0)"
    passed_default = raw_fail if spec.reverse_output else raw_pass
    failed_default = raw_pass if spec.reverse_output else raw_fail
    passed_sql = f"multiIf({final_pass}, 1, {final_fail}, 0, {passed_default})"
    failed_sql = f"multiIf({final_fail}, 1, {final_pass}, 0, {failed_default})"
    return score_sql, passed_sql, failed_sql


def _choice_labels_sql() -> str:
    return (
        "arrayFilter(x -> x != '', arrayMap(x -> trimBoth(x), multiIf("
        "JSONType(out) = 'Array', JSONExtract(out, 'Array(String)'), "
        "JSONType(out) = 'Object' AND JSONType(out, 'choices') = 'Array', "
        "JSONExtract(out, 'choices', 'Array(String)'), "
        "JSONType(out) = 'Object' AND JSONHas(out, 'choices') = 0, "
        f"[ifNull({_json_text('out', 'choice')}, '')], "
        "JSONType(out) = 'String', [JSONExtractString(out)], "
        "CAST([], 'Array(String)'))))"
    )


def _is_uuid_text(value: str) -> bool:
    try:
        UUID(str(value))
    except (TypeError, ValueError):
        return False
    return True


def _sanitize_key(key: str) -> str:
    if not key or not _SAFE_KEY_RE.match(key):
        raise ValueError(f"Invalid key: {key!r}")
    return key


# ---------------------------------------------------------------------------
# Metric resolution tables
# ---------------------------------------------------------------------------

# Persona extraction from call_metadata JSONB
# Persona data is stored in call_metadata.row_data.persona as a Python dict string
# (single-quoted keys/values). We convert single quotes to double quotes for JSON parsing.
# Note: values containing apostrophes (e.g. O'Brien) would break this — but PeerDB
# stores persona data from Python dicts which don't contain unescaped apostrophes
# in practice. If this becomes an issue, use a more targeted regex replacement.
_PERSONA_JSON_EXPR = "replaceAll(JSONExtractString(c.call_metadata, 'row_data', 'persona'), char(39), char(34))"

_PERSONA_NAME_EXPR = (
    f"if(JSONExtractString({_PERSONA_JSON_EXPR}, 'name') != '', "
    f"JSONExtractString({_PERSONA_JSON_EXPR}, 'name'), "
    "JSONExtractString(c.call_metadata, 'row_data', 'persona'))"
)


def _PERSONA_FIELD(field: str) -> str:
    return f"JSONExtractString({_PERSONA_JSON_EXPR}, '{field}')"


_SIMULATION_NAME_EXPR = (
    "dictGetOrDefault('simulate_run_test_dict', 'name', "
    "dictGetOrDefault('simulate_test_execution_dict', 'run_test_id', "
    "c.test_execution_id, toUUID('00000000-0000-0000-0000-000000000000')), '')"
)


def _CUSTOMER_LATENCY_FIELD(field: str) -> str:
    return f"JSONExtractFloat(c.customer_latency_metrics, 'systemMetrics', '{field}')"


# Nullable variant — returns NULL when the JSON key is absent so avg()
# skips the row instead of folding a 0 into the average.
def _CUSTOMER_LATENCY_FIELD_NULLABLE(field: str) -> str:
    return (
        "if(JSONHas(c.customer_latency_metrics, 'systemMetrics', "
        f"'{field}'), JSONExtractFloat(c.customer_latency_metrics, "
        f"'systemMetrics', '{field}'), CAST(NULL, 'Nullable(Float64)'))"
    )


SIMULATION_SYSTEM_METRICS: dict[str, tuple[str, str]] = {
    # Call counts & entity counts
    "call_count": ("simulate_call_execution", "1"),
    # Rate metrics emit a 0/1 indicator per row. ``avg`` is rescaled to a
    # percentage in ``_build_system_metric_query`` so users see 42% rather
    # than 0.42; ``sum`` / ``count`` keep their natural meaning (count of
    # successful or failed calls).
    "success_rate": (
        "simulate_call_execution",
        "CASE WHEN status = 'completed' THEN 1.0 ELSE 0.0 END",
    ),
    "failure_rate": (
        "simulate_call_execution",
        "CASE WHEN status IN ('failed', 'cancelled') THEN 1.0 ELSE 0.0 END",
    ),
    # Duration & timing
    "duration": ("simulate_call_execution", "duration_seconds"),
    "response_time": ("simulate_call_execution", "response_time_ms"),
    "agent_latency": ("simulate_call_execution", "avg_agent_latency_ms"),
    # Component latencies (STT/TTS/LLM). Use Nullable(Float64) so calls
    # whose customer_latency_metrics JSON is empty / missing the key are
    # skipped by avg() instead of being counted as 0 ms (which silently
    # collapses real values toward zero and looks like "no data").
    "stt_latency": (
        "simulate_call_execution",
        _CUSTOMER_LATENCY_FIELD_NULLABLE("transcriber"),
    ),
    "tts_latency": (
        "simulate_call_execution",
        _CUSTOMER_LATENCY_FIELD_NULLABLE("voice"),
    ),
    "llm_latency": (
        "simulate_call_execution",
        _CUSTOMER_LATENCY_FIELD_NULLABLE("model"),
    ),
    # Cost breakdown
    "total_cost": ("simulate_call_execution", "cost_cents"),
    "stt_cost": ("simulate_call_execution", "stt_cost_cents"),
    "llm_cost": ("simulate_call_execution", "llm_cost_cents"),
    "tts_cost": ("simulate_call_execution", "tts_cost_cents"),
    "customer_cost": ("simulate_call_execution", "customer_cost_cents"),
    # Score
    "overall_score": ("simulate_call_execution", "overall_score"),
    # Conversation metrics
    "message_count": ("simulate_call_execution", "message_count"),
    "user_interruptions": ("simulate_call_execution", "user_interruption_count"),
    "user_interruption_rate": ("simulate_call_execution", "user_interruption_rate"),
    "ai_interruptions": ("simulate_call_execution", "ai_interruption_count"),
    "ai_interruption_rate": ("simulate_call_execution", "ai_interruption_rate"),
    "user_wpm": ("simulate_call_execution", "user_wpm"),
    "bot_wpm": ("simulate_call_execution", "bot_wpm"),
    # ``talk_ratio`` is stored as ``agent_talk_time / customer_talk_time``
    # — an unbounded ratio that can exceed 1.0 (and therefore exceeded
    # 100% when the frontend rendered it as a percentage). Convert it to
    # the agent's share of total speaking time so the value is always
    # within [0, 100]. Mirrors test_execution.agent_talk_percentage.
    "talk_ratio": (
        "simulate_call_execution",
        "if(talk_ratio IS NULL OR talk_ratio <= 0, "
        "CAST(NULL, 'Nullable(Float64)'), "
        "(talk_ratio / (talk_ratio + 1)) * 100)",
    ),
    "stop_time_after_interruption": (
        "simulate_call_execution",
        "avg_stop_time_after_interruption_ms",
    ),
    # --- String dimensions (used as metrics with count_distinct) ---
    # "simulation" is a user-facing alias for "run_test" (same expression) —
    # dashboards created against either name resolve to the run-test's name.
    "simulation": ("simulate_call_execution", _SIMULATION_NAME_EXPR),
    "scenario": (
        "simulate_call_execution",
        "dictGetOrDefault('simulate_scenario_dict', 'name', c.scenario_id, '')",
    ),
    "agent_definition": (
        "simulate_call_execution",
        "dictGetOrDefault('simulate_agent_dict', 'agent_name', "
        "dictGetOrDefault('simulate_version_dict', 'agent_definition_id', "
        "c.agent_version_id, toUUID('00000000-0000-0000-0000-000000000000')), '')",
    ),
    "agent_version": (
        "simulate_call_execution",
        "concat("
        "dictGetOrDefault('simulate_agent_dict', 'agent_name', "
        "dictGetOrDefault('simulate_version_dict', 'agent_definition_id', "
        "c.agent_version_id, toUUID('00000000-0000-0000-0000-000000000000')), ''), "
        "' v', toString(dictGetOrDefault('simulate_version_dict', 'version_number', "
        "c.agent_version_id, toUInt32(0))))",
    ),
    "persona": ("simulate_call_execution", _PERSONA_NAME_EXPR),
    "call_type": ("simulate_call_execution", "c.simulation_call_type"),
    "status": ("simulate_call_execution", "c.status"),
    "ended_reason": ("simulate_call_execution", "c.ended_reason"),
    "scenario_type": (
        "simulate_call_execution",
        "dictGetOrDefault('simulate_scenario_dict', 'scenario_type', c.scenario_id, '')",
    ),
    "run_test": ("simulate_call_execution", _SIMULATION_NAME_EXPR),
    "test_execution": ("simulate_call_execution", "toString(c.test_execution_id)"),
    # Persona attributes
    "persona_gender": ("simulate_call_execution", _PERSONA_FIELD("gender")),
    "persona_age_group": ("simulate_call_execution", _PERSONA_FIELD("age_group")),
    "persona_location": ("simulate_call_execution", _PERSONA_FIELD("location")),
    "persona_profession": ("simulate_call_execution", _PERSONA_FIELD("profession")),
    "persona_personality": ("simulate_call_execution", _PERSONA_FIELD("personality")),
    "persona_communication_style": (
        "simulate_call_execution",
        _PERSONA_FIELD("communication_style"),
    ),
    "persona_accent": ("simulate_call_execution", _PERSONA_FIELD("accent")),
    "persona_language": ("simulate_call_execution", _PERSONA_FIELD("language")),
    "persona_conversation_speed": (
        "simulate_call_execution",
        _PERSONA_FIELD("conversation_speed"),
    ),
}

SIMULATION_METRIC_UNITS: dict[str, str] = {
    "call_count": "",
    "success_rate": "%",
    "failure_rate": "%",
    "duration": "s",
    "response_time": "ms",
    "agent_latency": "ms",
    "stt_latency": "ms",
    "tts_latency": "ms",
    "llm_latency": "ms",
    "total_cost": "cents",
    "stt_cost": "cents",
    "llm_cost": "cents",
    "tts_cost": "cents",
    "customer_cost": "cents",
    "overall_score": "",
    "message_count": "",
    "user_interruptions": "",
    "user_interruption_rate": "/min",
    "ai_interruptions": "",
    "ai_interruption_rate": "/min",
    "user_wpm": "wpm",
    "bot_wpm": "wpm",
    "talk_ratio": "%",
    "stop_time_after_interruption": "ms",
    # String dimension metrics (used with count/count_distinct)
    "simulation": "",
    "scenario": "",
    "agent_definition": "",
    "agent_version": "",
    "persona": "",
    "call_type": "",
    "status": "",
    "ended_reason": "",
    "scenario_type": "",
    "run_test": "",
    "test_execution": "",
    "persona_gender": "",
    "persona_age_group": "",
    "persona_location": "",
    "persona_profession": "",
    "persona_personality": "",
    "persona_communication_style": "",
    "persona_accent": "",
    "persona_language": "",
    "persona_conversation_speed": "",
}

SIMULATION_AGGREGATIONS: dict[str, str] = {
    "avg": "avg({col})",
    "median": "quantileExact(0.5)({col})",
    "max": "max({col})",
    "min": "min({col})",
    "p25": "quantileExact(0.25)({col})",
    "p50": "quantileExact(0.5)({col})",
    "p75": "quantileExact(0.75)({col})",
    "p90": "quantileExact(0.9)({col})",
    "p95": "quantileExact(0.95)({col})",
    "p99": "quantileExact(0.99)({col})",
    "count": "count()",
    "count_distinct": "uniqExact({col})",
    "sum": "sum({col})",
}

# Breakdown dimensions for simulation
SIMULATION_BREAKDOWN_COLUMNS: dict[str, str] = {
    "simulation": _SIMULATION_NAME_EXPR,
    "scenario": "dictGetOrDefault('simulate_scenario_dict', 'name', c.scenario_id, '')",
    "agent_definition": (
        "dictGetOrDefault('simulate_agent_dict', 'agent_name', "
        "dictGetOrDefault('simulate_version_dict', 'agent_definition_id', "
        "c.agent_version_id, toUUID('00000000-0000-0000-0000-000000000000')), '')"
    ),
    "agent_version": (
        "concat("
        "dictGetOrDefault('simulate_agent_dict', 'agent_name', "
        "dictGetOrDefault('simulate_version_dict', 'agent_definition_id', "
        "c.agent_version_id, toUUID('00000000-0000-0000-0000-000000000000')), ''), "
        "' v', toString(dictGetOrDefault('simulate_version_dict', 'version_number', "
        "c.agent_version_id, toUInt32(0))))"
    ),
    "persona": _PERSONA_NAME_EXPR,
    "call_type": "c.simulation_call_type",
    "status": "c.status",
    "ended_reason": "c.ended_reason",
    "scenario_type": "dictGetOrDefault('simulate_scenario_dict', 'scenario_type', c.scenario_id, '')",
    "persona_gender": _PERSONA_FIELD("gender"),
    "persona_age_group": _PERSONA_FIELD("age_group"),
    "persona_location": _PERSONA_FIELD("location"),
    "persona_profession": _PERSONA_FIELD("profession"),
    "persona_personality": _PERSONA_FIELD("personality"),
    "persona_communication_style": _PERSONA_FIELD("communication_style"),
    "persona_accent": _PERSONA_FIELD("accent"),
    "persona_language": _PERSONA_FIELD("language"),
    "persona_conversation_speed": _PERSONA_FIELD("conversation_speed"),
    # Test & Run dimensions (chain: call -> test_execution -> run_test)
    "run_test": _SIMULATION_NAME_EXPR,
    "test_execution": "toString(c.test_execution_id)",
}

# Filter dimensions for simulation
SIMULATION_FILTER_COLUMNS: dict[str, str] = {
    "simulation": _SIMULATION_NAME_EXPR,
    "scenario": "dictGetOrDefault('simulate_scenario_dict', 'name', c.scenario_id, '')",
    "agent_definition": (
        "dictGetOrDefault('simulate_agent_dict', 'agent_name', "
        "dictGetOrDefault('simulate_version_dict', 'agent_definition_id', "
        "c.agent_version_id, toUUID('00000000-0000-0000-0000-000000000000')), '')"
    ),
    "agent_version": (
        "concat("
        "dictGetOrDefault('simulate_agent_dict', 'agent_name', "
        "dictGetOrDefault('simulate_version_dict', 'agent_definition_id', "
        "c.agent_version_id, toUUID('00000000-0000-0000-0000-000000000000')), ''), "
        "' v', toString(dictGetOrDefault('simulate_version_dict', 'version_number', "
        "c.agent_version_id, toUInt32(0))))"
    ),
    "persona": _PERSONA_NAME_EXPR,
    "call_type": "c.simulation_call_type",
    "status": "c.status",
    "ended_reason": "c.ended_reason",
    "scenario_type": "dictGetOrDefault('simulate_scenario_dict', 'scenario_type', c.scenario_id, '')",
    "persona_gender": _PERSONA_FIELD("gender"),
    "persona_age_group": _PERSONA_FIELD("age_group"),
    "persona_location": _PERSONA_FIELD("location"),
    "persona_profession": _PERSONA_FIELD("profession"),
    "persona_personality": _PERSONA_FIELD("personality"),
    "persona_communication_style": _PERSONA_FIELD("communication_style"),
    "persona_accent": _PERSONA_FIELD("accent"),
    "persona_language": _PERSONA_FIELD("language"),
    "persona_conversation_speed": _PERSONA_FIELD("conversation_speed"),
    # Test & Run dimensions
    "run_test": _SIMULATION_NAME_EXPR,
    "test_execution": "toString(c.test_execution_id)",
    # Numeric columns — needed so range operators (>, <, between, …) on
    # call.duration / latencies / costs actually filter instead of being
    # silently dropped. JSON-derived latencies use the nullable extractor
    # so missing keys don't compare against 0.
    "duration": "c.duration_seconds",
    "response_time": "c.response_time_ms",
    "agent_latency": "c.avg_agent_latency_ms",
    "stt_latency": _CUSTOMER_LATENCY_FIELD_NULLABLE("transcriber"),
    "tts_latency": _CUSTOMER_LATENCY_FIELD_NULLABLE("voice"),
    "llm_latency": _CUSTOMER_LATENCY_FIELD_NULLABLE("model"),
    "total_cost": "c.cost_cents",
    "stt_cost": "c.stt_cost_cents",
    "llm_cost": "c.llm_cost_cents",
    "tts_cost": "c.tts_cost_cents",
    "customer_cost": "c.customer_cost_cents",
    "overall_score": "c.overall_score",
    "message_count": "c.message_count",
    "user_interruptions": "c.user_interruption_count",
    "user_interruption_rate": "c.user_interruption_rate",
    "ai_interruptions": "c.ai_interruption_count",
    "ai_interruption_rate": "c.ai_interruption_rate",
    "user_wpm": "c.user_wpm",
    "bot_wpm": "c.bot_wpm",
    # Filter on the raw stored ratio (unbounded) — the SYSTEM_METRICS
    # entry only converts to a percentage for display/aggregation.
    "talk_ratio": "c.talk_ratio",
    "stop_time_after_interruption": "c.avg_stop_time_after_interruption_ms",
}


class SimulationQueryBuilder(DashboardQueryBuilderBase):
    """Translates a simulation widget query_config into ClickHouse SQL.

    Queries the ``simulate_call_execution`` table with dictionary lookups
    for denormalized scenario/agent/version fields.
    """

    def __init__(self, query_config: dict) -> None:
        super().__init__(query_config)
        self.organization_id = query_config.get("organization_id", "")
        self.workspace_id = query_config.get("workspace_id", "")
        self.agent_definition_ids = query_config.get("agent_definition_ids", [])

    def _resolve_eval_binding(
        self, metric: dict, fallback_identifier: str
    ) -> tuple[str, SimulateEvalConfig | None]:
        """Resolve a simulation eval metric to ``(eval_key, config | None)``."""

        explicit_key = str(metric.get("eval_key") or "")
        if explicit_key and not _is_uuid_text(explicit_key):
            return explicit_key, None

        property_id = str(metric.get("property_id") or "")
        if (
            not explicit_key
            and not property_id
            and not _is_uuid_text(str(fallback_identifier))
        ):
            return str(fallback_identifier), None

        from simulate.models.eval_config import SimulateEvalConfig
        from tracer.utils.property_registry import parse_property_registry_id

        configs = SimulateEvalConfig.objects.select_related("eval_template").filter(
            deleted=False,
            run_test__deleted=False,
        )
        if self.organization_id:
            configs = configs.filter(run_test__organization_id=self.organization_id)
        if self.workspace_id:
            configs = configs.filter(run_test__workspace_id=self.workspace_id)
        if self.agent_definition_ids:
            configs = configs.filter(
                run_test__agent_definition_id__in=self.agent_definition_ids
            )

        if explicit_key:
            config = configs.filter(id=explicit_key).first()
            if config is not None:
                return str(config.id), config
            return explicit_key, None
        if property_id:
            try:
                decoded = parse_property_registry_id(property_id)
            except ValueError as exc:
                raise InvalidMetricCombinationError(
                    "Invalid simulation eval property identity."
                ) from exc
            definition_id = decoded["metric_name"]
            if decoded["property_kind"] == "eval_config":
                rows = list(configs.filter(id=definition_id)[:2])
            elif decoded["property_kind"] in {"eval_template", "eval"}:
                rows = list(configs.filter(eval_template_id=definition_id)[:3])
            else:
                rows = []
        else:
            # Explicit compatibility path for pre-registry saved widgets: the
            # identifier historically meant a template UUID.
            rows = list(configs.filter(eval_template_id=fallback_identifier)[:3])

        if not rows:
            raise InvalidMetricCombinationError(
                "The selected simulation evaluation is not available in this workspace."
            )
        keys = {str(row.id) for row in rows}
        if len(keys) != 1:
            raise InvalidMetricCombinationError(
                "The selected evaluation maps to multiple simulation outputs."
            )
        return str(rows[0].id), rows[0]

    # ------------------------------------------------------------------
    # Time range
    # ------------------------------------------------------------------

    def parse_time_range(self) -> tuple[datetime, datetime]:
        tr = self.config.get("time_range", {})
        preset = tr.get("preset")
        custom_start = tr.get("custom_start")
        custom_end = tr.get("custom_end")
        now = datetime.now(UTC)

        if custom_start and custom_end:
            return _parse_dt(custom_start), _parse_dt(custom_end)

        if preset == "today":
            return now.replace(hour=0, minute=0, second=0, microsecond=0), now
        if preset == "yesterday":
            yesterday = now - timedelta(days=1)
            return (
                yesterday.replace(hour=0, minute=0, second=0, microsecond=0),
                yesterday.replace(hour=23, minute=59, second=59, microsecond=999999),
            )

        delta = PRESET_RANGES.get(preset)
        if delta:
            return now - delta, now
        return now - timedelta(days=30), now

    # ------------------------------------------------------------------
    # Single-metric query
    # ------------------------------------------------------------------

    def build_metric_query(self, metric: dict) -> tuple[str, dict]:
        metric_type = metric.get("type", "system_metric")
        metric_name = metric.get("id") or metric.get("name", "")
        aggregation = self._effective_aggregation(metric)
        per_metric_filters = metric.get("filters", [])

        start_date, end_date = self.parse_time_range()
        bucket_fn = GRANULARITY_TO_CH.get(self.granularity, "toStartOfDay")

        params: dict[str, Any] = {
            "start_date": start_date,
            "end_date": end_date,
        }

        if self.workspace_id:
            params["workspace_id"] = self.workspace_id
        if self.agent_definition_ids:
            params["agent_definition_ids"] = self.agent_definition_ids

        if metric_type == "system_metric":
            query, params = self._build_system_metric_query(
                metric_name, aggregation, bucket_fn, per_metric_filters, params
            )
        elif metric_type == "eval_metric":
            query, params = self._build_eval_metric_query(
                metric, aggregation, bucket_fn, per_metric_filters, params
            )
        else:
            raise ValueError(f"Unknown simulation metric type: {metric_type}")
        if self.config.get("exact_snapshot_dimensions"):
            query = self._replace_dictionary_dimensions(query)
        return query, params

    @staticmethod
    def _replace_dictionary_dimensions(query: str) -> str:
        """Replace independently refreshed dictionaries with frozen CDC joins."""

        if "dictGet" not in query:
            return query
        query = query.replace(
            SIMULATION_BREAKDOWN_COLUMNS["agent_version"],
            "concat(ifNull(exact_agent.agent_name, ''), ' v', "
            "toString(ifNull(exact_version.version_number, toUInt32(0))))",
        )
        query = query.replace(
            SIMULATION_BREAKDOWN_COLUMNS["agent_definition"],
            "ifNull(exact_agent.agent_name, '')",
        )
        query = query.replace(
            _SIMULATION_NAME_EXPR,
            "ifNull(exact_run_test.name, '')",
        )
        scenario_lookup = re.compile(
            r"dictGetOrDefault\(\s*'simulate_scenario_dict'\s*,\s*"
            r"'(?P<column>name|scenario_type|workspace_id)'\s*,\s*"
            r"c\.scenario_id\s*,\s*(?:''|NULL)\s*\)"
        )

        def replace_scenario(match: re.Match) -> str:
            expression = f"exact_scenario.{match.group('column')}"
            return (
                expression
                if match.group("column") == "workspace_id"
                else f"ifNull({expression}, '')"
            )

        query = scenario_lookup.sub(replace_scenario, query)
        query = re.sub(
            r"dictGetOrDefault\(\s*'simulate_version_dict'\s*,\s*"
            r"'agent_definition_id'\s*,\s*c\.agent_version_id\s*,\s*"
            r"toUUID\('00000000-0000-0000-0000-000000000000'\)\s*\)",
            "ifNull(exact_version.agent_definition_id, "
            "toUUID('00000000-0000-0000-0000-000000000000'))",
            query,
        )
        if "dictGet" in query:
            raise ValueError("unsupported mutable simulation dictionary lookup")

        source = "FROM simulate_call_execution AS c FINAL"
        if source not in query:
            raise ValueError("simulation exact query has no mutable source")
        joins = """
LEFT JOIN simulate_scenarios AS exact_scenario FINAL
  ON exact_scenario.id = c.scenario_id
 AND exact_scenario._peerdb_is_deleted = 0
 AND exact_scenario.deleted = 0
LEFT JOIN simulate_agent_version AS exact_version FINAL
  ON exact_version.id = c.agent_version_id
 AND exact_version._peerdb_is_deleted = 0
 AND exact_version.deleted = 0
LEFT JOIN simulate_agent_definition AS exact_agent FINAL
  ON exact_agent.id = exact_version.agent_definition_id
 AND exact_agent._peerdb_is_deleted = 0
 AND exact_agent.deleted = 0
LEFT JOIN simulate_test_execution AS exact_test_execution FINAL
  ON exact_test_execution.id = c.test_execution_id
 AND exact_test_execution._peerdb_is_deleted = 0
 AND exact_test_execution.deleted = 0
LEFT JOIN simulate_run_test AS exact_run_test FINAL
  ON exact_run_test.id = exact_test_execution.run_test_id
 AND exact_run_test._peerdb_is_deleted = 0
 AND exact_run_test.deleted = 0""".strip()
        return query.replace(source, f"{source}\n{joins}", 1)

    def build_all_queries(self) -> list[tuple[str, dict, dict]]:
        results = []
        for metric in self.metrics:
            sql, params = self.build_metric_query(metric)
            metric_info = {
                "id": metric.get("id", ""),
                "name": metric.get("displayName")
                or metric.get("display_name")
                or metric.get("name", ""),
                "type": metric.get("type", "system_metric"),
                "aggregation": self._effective_aggregation(metric),
            }
            results.append((sql, params, metric_info))
        return results

    # ------------------------------------------------------------------
    # System metric
    # ------------------------------------------------------------------

    def _build_system_metric_query(
        self,
        metric_name: str,
        aggregation: str,
        bucket_fn: str,
        per_metric_filters: list[dict],
        params: dict,
    ) -> tuple[str, dict]:
        if metric_name not in SIMULATION_SYSTEM_METRICS:
            raise ValueError(f"Unknown simulation system metric: {metric_name}")
        _, col_expr = SIMULATION_SYSTEM_METRICS[metric_name]

        if metric_name in _STRING_DIMENSION_METRICS:
            is_present = f"{col_expr} IS NOT NULL AND {col_expr} != ''"
            if aggregation != "count":
                agg_expr = f"uniqExactIf({col_expr}, {is_present})"
            else:
                agg_expr = f"countIf({is_present})"
        else:
            agg_expr = SIMULATION_AGGREGATIONS.get(aggregation, "avg({col})").format(
                col=col_expr
            )

        if metric_name in _RATE_INDICATOR_METRICS:
            agg_expr = rescale_rate_to_percent(agg_expr, aggregation)

        select_parts = [f"{bucket_fn}(c.created_at) AS time_bucket"]
        group_parts = ["time_bucket"]
        order_parts = ["time_bucket"]

        breakdown_expr = self._breakdown_select()
        if breakdown_expr:
            select_parts.append(f"{breakdown_expr} AS breakdown_value")
            group_parts.append("breakdown_value")
            order_parts.append("breakdown_value")

        select_parts.append(f"{agg_expr} AS value")

        where_clauses = self._build_base_where(params)
        where_clauses = self._apply_filters(
            where_clauses, self.global_filters + per_metric_filters, params
        )

        query = (
            f"SELECT {', '.join(select_parts)}\n"
            f"FROM simulate_call_execution AS c FINAL\n"
            f"WHERE {' AND '.join(where_clauses)}\n"
            f"GROUP BY {', '.join(group_parts)}\n"
            f"ORDER BY {', '.join(order_parts)}"
        )
        return query, params

    # ------------------------------------------------------------------
    # Eval metric (from eval_outputs JSONB)
    # ------------------------------------------------------------------

    def _build_eval_metric_query(
        self,
        metric: dict,
        aggregation: str,
        bucket_fn: str,
        per_metric_filters: list[dict],
        params: dict,
    ) -> tuple[str, dict]:
        """Query eval results stored in eval_outputs JSONB on call_execution.

        eval_outputs format:
        {"<eval_config_id>": {"output": ..., "output_type": ..., "status": ..., ...}}
        """
        config_id = (
            metric.get("config_id", "") or metric.get("id") or metric.get("name", "")
        )
        eval_key, eval_config = self._resolve_eval_binding(metric, config_id)
        eval_key = _sanitize_key(eval_key)
        output_type = metric.get("output_type", "SCORE")
        params["eval_config_id"] = eval_key

        spec: EvalScoringSpec | None = None
        if (
            eval_config is not None
            and getattr(eval_config, "eval_template", None) is not None
        ):
            from simulate.services.run_results_v3_scoring import (
                resolve_eval_scoring_spec,
            )

            spec = resolve_eval_scoring_spec(eval_config)

        score_sql, passed_sql, failed_sql = _eval_cell_sql(spec)

        if output_type == "PASS_FAIL":
            pass_fail_aggs = ("pass_rate", "fail_rate", "pass_count", "fail_count")
            if aggregation not in (*pass_fail_aggs, "count"):
                aggregation = "pass_rate"
            if aggregation == "pass_rate":
                agg_expr = (
                    f"countIf({passed_sql}) * 100.0 "
                    f"/ nullIf(countIf(({passed_sql}) OR ({failed_sql})), 0)"
                )
            elif aggregation == "fail_rate":
                agg_expr = (
                    f"countIf({failed_sql}) * 100.0 "
                    f"/ nullIf(countIf(({passed_sql}) OR ({failed_sql})), 0)"
                )
            elif aggregation == "pass_count":
                agg_expr = f"countIf({passed_sql})"
            elif aggregation == "fail_count":
                agg_expr = f"countIf({failed_sql})"
            else:
                agg_expr = "count()"
        elif output_type == "CHOICE":
            if aggregation == "count_distinct":
                agg_expr = f"length(groupUniqArrayArray({_choice_labels_sql()}))"
            else:
                agg_expr = "count()"
        else:
            agg_expr = SIMULATION_AGGREGATIONS.get(aggregation, "avg({col})").format(
                col=score_sql
            )

        inner_select_parts = [f"{bucket_fn}(c.created_at) AS time_bucket"]
        outer_select_parts = ["time_bucket"]
        group_parts = ["time_bucket"]
        order_parts = ["time_bucket"]

        breakdown_expr = self._breakdown_select()
        if breakdown_expr:
            inner_select_parts.append(f"{breakdown_expr} AS breakdown_value")
            outer_select_parts.append("breakdown_value")
            group_parts.append("breakdown_value")
            order_parts.append("breakdown_value")

        inner_select_parts.append(
            f"JSONExtractRaw(c.eval_outputs, '{eval_key}') AS entry"
        )
        inner_select_parts.append("JSONExtractRaw(entry, 'output') AS out")
        outer_select_parts.append(f"{agg_expr} AS value")

        where_clauses = self._build_base_where(params)
        where_clauses = self._apply_filters(
            where_clauses, self.global_filters + per_metric_filters, params
        )

        inner_query = (
            f"SELECT {', '.join(inner_select_parts)}\n"
            "FROM simulate_call_execution AS c FINAL\n"
            f"WHERE {' AND '.join(where_clauses)}"
        )
        outer_where = [
            "entry != ''",
            _eval_measured_sql(),
        ]
        query = (
            f"SELECT {', '.join(outer_select_parts)}\n"
            f"FROM (\n{inner_query}\n)\n"
            f"WHERE {' AND '.join(outer_where)}\n"
            f"GROUP BY {', '.join(group_parts)}\n"
            f"ORDER BY {', '.join(order_parts)}"
        )
        return query, params

    # ------------------------------------------------------------------
    # Result formatting
    # ------------------------------------------------------------------

    def format_results(
        self,
        metric_results: list[tuple[dict, list[dict]]],
    ) -> dict:
        start_date, end_date = self.parse_time_range()
        all_buckets = _generate_time_buckets(start_date, end_date, self.granularity)
        formatted_metrics = []

        for metric_info, rows in metric_results:
            formatted_metrics.append(
                self._format_metric_result(
                    metric_info, rows, all_buckets, SIMULATION_METRIC_UNITS
                )
            )

        return {
            "metrics": formatted_metrics,
            "time_range": {
                "start": start_date.isoformat(),
                "end": end_date.isoformat(),
            },
            "granularity": self.granularity,
        }

    # ------------------------------------------------------------------
    # Private helpers
    # ------------------------------------------------------------------

    def _breakdown_select(self) -> str | None:
        if not self.breakdowns:
            return None
        bd = self.breakdowns[0]
        source = bd.get("source")
        if source and source != "simulation":
            return None
        if bd.get("type", "system_metric") != "system_metric":
            raise InvalidMetricCombinationError(
                "Simulation breakdowns do not support this property type."
            )
        bd_name = bd.get("name", "")
        col = SIMULATION_BREAKDOWN_COLUMNS.get(bd_name)
        if col:
            return col
        raise InvalidMetricCombinationError(
            f"Unsupported simulation breakdown dimension: {bd_name}"
        )

    def _effective_aggregation(self, metric: dict) -> str:
        metric_type = metric.get("type", "system_metric")
        metric_name = metric.get("id") or metric.get("name", "")
        aggregation = metric.get("aggregation", "avg")

        if metric_type == "system_metric":
            if metric_name == "call_count" and aggregation not in ("count", "sum"):
                return "count"
            if metric_name in _STRING_DIMENSION_METRICS:
                return "count" if aggregation == "count" else "count_distinct"
            return aggregation

        if metric_type == "eval_metric":
            output_type = metric.get("output_type", "SCORE")
            if output_type == "PASS_FAIL":
                pass_fail_aggs = {"pass_rate", "fail_rate", "pass_count", "fail_count"}
                return (
                    aggregation
                    if aggregation in (*pass_fail_aggs, "count")
                    else "pass_rate"
                )
            if output_type == "CHOICE":
                return (
                    aggregation
                    if aggregation in ("count", "count_distinct")
                    else "count"
                )

        return aggregation

    def _build_base_where(self, params: dict) -> list[str]:
        clauses = [
            "c._peerdb_is_deleted = 0",
            "c.deleted = 0",
            "c.created_at >= %(start_date)s",
            "c.created_at < %(end_date)s",
        ]
        if self.workspace_id:
            # Filter via scenario's workspace
            clauses.append(
                "dictGetOrDefault('simulate_scenario_dict', 'workspace_id', "
                "c.scenario_id, NULL) = toUUID(%(workspace_id)s)"
            )
        if self.agent_definition_ids:
            clauses.append(
                "dictGetOrDefault('simulate_version_dict', 'agent_definition_id', "
                "c.agent_version_id, toUUID('00000000-0000-0000-0000-000000000000')) "
                "IN %(agent_definition_ids)s"
            )
        return clauses

    def _apply_filters(
        self,
        clauses: list[str],
        filters: list[dict],
        params: dict,
    ) -> list[str]:
        idx = 0
        for f in filters:
            # Skip filters scoped to other sources (trace / dataset). The
            # frontend can mix filters from multiple sources on a single
            # widget config; without this guard, a trace-scoped filter
            # like ``model = 'gpt-4o'`` would be silently dropped here
            # (no matching column) — but more importantly, simulation
            # filters with an explicit ``source`` are picked up cleanly.
            f_source = f.get("source")
            if f_source and f_source != "simulation":
                continue

            f_type = f.get("metric_type", "")
            f_name = f.get("metric_name", "")
            op = f.get("operator", "")
            val = f.get("value")

            if f_type != "system_metric":
                raise InvalidMetricCombinationError(
                    "Simulation filters do not support this property type."
                )

            col = SIMULATION_FILTER_COLUMNS.get(f_name)
            if not col:
                raise InvalidMetricCombinationError(
                    f"Unsupported simulation filter dimension: {f_name}"
                )

            if op in ("is_set", "is_not_set"):
                null_test = (
                    build_null_test_predicate(col, _PRESENCE_FILTER_OP_ALIAS[op])
                    or "0 = 1"
                )
                if f_name not in _STRING_DIMENSION_METRICS:
                    clauses.append(null_test)
                elif op == "is_set":
                    # Nullable string columns (ended_reason) hold NULL or ''.
                    clauses.append(f"({null_test} AND {col} {FILTER_OPERATORS[op]})")
                else:
                    clauses.append(f"({null_test} OR {col} {FILTER_OPERATORS[op]})")
                continue

            if val is None or val == "" or val == []:
                continue

            if op in ("between", "not_between"):
                if isinstance(val, list) and len(val) == 2:
                    lo_key = f"sf_{idx}_lo"
                    hi_key = f"sf_{idx}_hi"
                    params[lo_key] = _coerce_filter_value(val[0], "equal_to")
                    params[hi_key] = _coerce_filter_value(val[1], "equal_to")
                    neg = "NOT " if op == "not_between" else ""
                    clauses.append(f"{col} {neg}BETWEEN %({lo_key})s AND %({hi_key})s")
                    idx += 1
                continue

            op_tpl = FILTER_OPERATORS.get(op)
            if op_tpl:
                param_key = f"sf_{idx}_val"
                op_sql = op_tpl.format(prefix="sf_", idx=idx)
                clauses.append(f"{col} {op_sql}")
                params[param_key] = _coerce_filter_value(val, op)
                idx += 1

        return clauses

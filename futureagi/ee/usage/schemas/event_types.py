"""Canonical billing event type identifiers.

Matches the keys under `api_call_types` in billing.yaml.
Adding a new billable feature:
  1. Add the event_type here (in BillingEventType or V2BillingEventType)
  2. Add it to billing.yaml under api_call_types or pricing_v2.v2_call_types
  3. Call emit(UsageEvent(org_id=..., event_type=BillingEventType.YOUR_FEATURE))
"""

from __future__ import annotations

from enum import Enum


class BillingEventType(str, Enum):  # noqa: UP042
    """All billable event types in the system.

    Values match `api_call_types` keys in billing.yaml.
    """

    # ── AI Credits ──
    TURING_LARGE_EVALUATOR = "turing_large_evaluator"
    TURING_SMALL_EVALUATOR = "turing_small_evaluator"
    TURING_FLASH_EVALUATOR = "turing_flash_evaluator"
    PROTECT_EVALUATOR = "protect_evaluator"
    PROTECT_FLASH_EVALUATOR = "protect_flash_evaluator"
    CODE_EVALUATOR = "code_evaluator"
    SYNTHETIC_DATA_GENERATION = "synthetic_data_generation"
    ERROR_LOCALIZER = "error_localizer"
    TRACE_ERROR_ANALYSIS = "trace_error_analysis"
    AUTO_ANNOTATION = "auto_annotation"
    AI_PROMPT_CREATION = "ai_prompt_creation"
    AI_PROMPT_IMPROVEMENT = "ai_prompt_improvement"
    EVAL_EXPLANATION = "eval_explanation"
    FALCON_AI_CHAT = "falcon_ai_chat"
    HARNESS_AUTHORING = "harness_authoring"
    JEV_EVALUATOR = "jev_evaluator"
    INSIGHTS_REPORT = "insights_report"
    AGENT_FIX = "agent_fix"

    # ── Storage ──
    OBSERVE_ADD = "observe_add"
    VOICE_RECORDING_STORAGE = "voice_recording_storage"
    KB_STORAGE = "kb_storage"

    # ── Gateway ──
    GATEWAY_REQUEST = "gateway_request"
    GATEWAY_CACHE_HIT = "gateway_cache_hit"
    # Stored gateway log bytes metered when Gateway Log Storage is ON
    # (raw_050 @ $0.50/GB or observe_100 @ $1.00/GB). Never emitted when OFF.
    # Matches billing.yaml `api_call_types.gateway_log_bytes` (divisor 1e9 -> dimension `gateway_logs_gb`).
    GATEWAY_LOG_BYTES = "gateway_log_bytes"
    # USD micros billed for managed-model calls, already paid from prepaid
    # managed credits. Its own dimension: never ai_credits, which would mark
    # the spend up a second time.
    GATEWAY_MANAGED_SPEND = "gateway_managed_spend"

    # ── Simulation ──
    VOICE_CALL = "voice_call"
    TEXT_CALL = "text_call"

    # ── Tracing ──
    TRACING_EVENT = "tracing_event"


class V2BillingEventType(str, Enum):  # noqa: UP042
    """Native Pricing V2 metering event types consumed by the V2 usage pipeline."""

    # ── Sandboxes ──
    SANDBOX_VCPU_SECONDS = "sandbox_vcpu_seconds"
    SANDBOX_RAM_GIB_SECONDS = "sandbox_ram_gib_seconds"
    SANDBOX_VCPU_HOURS = "sandbox_vcpu_hours"
    SANDBOX_RAM_GIB_HOURS = "sandbox_ram_gib_hours"
    SANDBOX_PERF_VCPU_SECONDS = "sandbox_perf_vcpu_seconds"
    SANDBOX_PERF_RAM_GIB_SECONDS = "sandbox_perf_ram_gib_seconds"
    SANDBOX_PERF_VCPU_HOURS = "sandbox_perf_vcpu_hours"
    SANDBOX_PERF_RAM_GIB_HOURS = "sandbox_perf_ram_gib_hours"
    SANDBOX_GPU_T4_SECONDS = "sandbox_gpu_t4_seconds"
    SANDBOX_GPU_L4_SECONDS = "sandbox_gpu_l4_seconds"
    SANDBOX_GPU_A10G_SECONDS = "sandbox_gpu_a10g_seconds"
    SANDBOX_GPU_L40S_SECONDS = "sandbox_gpu_l40s_seconds"
    SANDBOX_GPU_A100_40_SECONDS = "sandbox_gpu_a100_40_seconds"
    SANDBOX_GPU_A100_80_SECONDS = "sandbox_gpu_a100_80_seconds"
    SANDBOX_GPU_H100_SECONDS = "sandbox_gpu_h100_seconds"
    SANDBOX_GPU_H200_SECONDS = "sandbox_gpu_h200_seconds"
    SANDBOX_GPU_B200_SECONDS = "sandbox_gpu_b200_seconds"
    SANDBOX_VOLUME_GB_MONTH = "sandbox_volume_gb_month"
    SANDBOX_STORAGE_GB_MONTH = "sandbox_storage_gb_month"
    SANDBOX_SNAPSHOT_GB_MONTH = "sandbox_snapshot_gb_month"
    SANDBOX_EGRESS_BYTES = "sandbox_egress_bytes"
    SANDBOX_EGRESS_GB = "sandbox_egress_gb"

    # ── Platform & Managed State ──
    KEPT_FILES_GB_MONTH = "kept_files_gb_month"
    OBJECT_STORAGE_GB_MONTH = "object_storage_gb_month"
    SETUP_HELPER_RUNS = "setup_helper_runs"

    # ── Deployments ──
    DEPLOYMENT_VCPU_SECONDS = "deployment_vcpu_seconds"
    DEPLOYMENT_RAM_GIB_SECONDS = "deployment_ram_gib_seconds"
    DEPLOYMENT_VCPU_HOURS = "deployment_vcpu_hours"
    DEPLOYMENT_RAM_GIB_HOURS = "deployment_ram_gib_hours"
    DEPLOYMENT_EDGE_REQUESTS = "deployment_edge_requests"
    POSTGRES_CU_HOURS = "postgres_cu_hours"
    POSTGRES_STORAGE_GB_MONTH = "postgres_storage_gb_month"
    KV_COMMANDS = "kv_commands"
    KV_STORAGE_GB_MONTH = "kv_storage_gb_month"

    # ── Observe & Retention ──
    OBSERVE_INGEST_BYTES = "observe_ingest_bytes"
    OBSERVE_INGEST_GB = "observe_ingest_gb"
    EVAL_RESULT_BYTES = "eval_result_bytes"
    SIM_RECORDING_BYTES = "sim_recording_bytes"
    ERROR_FEED_TRACES = "error_feed_traces"

    # ── Gateway, MCP & Triggers ──
    GATEWAY_LOG_BYTES = "gateway_log_bytes"
    GATEWAY_LOGS_GB = "gateway_logs_gb"
    GATEWAY_MANAGED_SPEND = "gateway_managed_spend"
    MODEL_PASSTHROUGH_USD = "model_passthrough_usd"
    MODEL_PASSTHROUGH_MICROS = "model_passthrough_micros"
    MCP_BYO_CALLS = "mcp_byo_calls"
    MCP_MANAGED_CALLS = "mcp_managed_calls"
    PAID_TOOL_UPSTREAM_USD = "paid_tool_upstream_usd"
    PAID_TOOL_UPSTREAM_MICROS = "paid_tool_upstream_micros"
    TRIGGER_EVENTS = "trigger_events"

    # ── Memory ──
    MEMORY_STORAGE_GB_MONTH = "memory_storage_gb_month"
    MEMORY_EXTRACTION_TOKENS = "memory_extraction_tokens"
    MEMORY_DREAMING_TOKENS = "memory_dreaming_tokens"
    MEMORY_VAULT_TOKENS = "memory_vault_tokens"

    # ── Evaluate & Protect ──
    PROTECT_AI_CHECKS = "protect_ai_checks"
    EVAL_CODE_CHECKS = "eval_code_checks"
    EVAL_JUDGE_RUNS = "eval_judge_runs"

    # ── Simulate ──
    VOICE_SIM_MINUTES = "voice_sim_minutes"
    VOICE_SIM_SECONDS = "voice_sim_seconds"
    REAL_CALL_SCORING_MINUTES = "real_call_scoring_minutes"
    RL_ENVIRONMENT_MODEL_USD = "rl_environment_model_usd"
    RL_ENVIRONMENT_MODEL_MICROS = "rl_environment_model_micros"
